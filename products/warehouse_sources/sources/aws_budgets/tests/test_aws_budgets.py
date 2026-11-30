import json
import datetime as dt
from collections.abc import Callable, Iterator
from typing import Any, Optional, cast

import pytest
import time_machine
from unittest import mock

import requests
import structlog
from botocore.credentials import Credentials
from tenacity import wait_none

from products.warehouse_sources.sources.aws_budgets import aws_budgets
from products.warehouse_sources.sources.aws_budgets._config import AwsBudgetsSourceConfig
from products.warehouse_sources.sources.aws_budgets.aws_budgets import (
    AwsBudgetsError,
    AwsBudgetsResumeConfig,
    BudgetRef,
    error_for_response,
    fetch_account_id,
    get_rows,
    normalize_budget,
    probe_endpoint_permissions,
    resolve_history_window,
    resume_position,
    send_operation,
    validate_credentials,
)
from products.warehouse_sources.sources.aws_budgets.source import AwsBudgetsSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    activate_safe_point,
    scripted_network,
    source_inputs,
)

LOGGER = structlog.get_logger()
CREDENTIALS = Credentials("key", "secret")

ACCOUNT_ID = "123456789012"

MARCH_1 = 1709251200  # 2024-03-01T00:00:00Z
APRIL_1 = 1711929600  # 2024-04-01T00:00:00Z


class FakeResumeManager(ResumableSourceManager[AwsBudgetsResumeConfig]):
    def __init__(self, state: Optional[AwsBudgetsResumeConfig] = None) -> None:
        self.state = state
        self.saved: list[AwsBudgetsResumeConfig] = []
        self.cleared = False

    def can_resume(self) -> bool:
        return self.state is not None

    def load_state(self) -> Optional[AwsBudgetsResumeConfig]:
        return self.state

    def save_state(self, data: AwsBudgetsResumeConfig) -> None:
        self.saved.append(data)

    def clear_state(self) -> None:
        self.cleared = True


def without_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cast(Any, send_operation).retry, "wait", wait_none())


def make_response(
    status_code: int, payload: Optional[dict[str, Any]] = None, headers: Optional[dict[str, str]] = None
) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    response._content = json.dumps(payload if payload is not None else {}).encode()
    return response


def make_xml_response(status_code: int, body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()
    return response


def budgets_page(budgets: list[dict[str, Any]], next_token: Optional[str] = None) -> dict[str, Any]:
    body: dict[str, Any] = {"Budgets": budgets}
    if next_token is not None:
        body["NextToken"] = next_token
    return body


def history_page(
    amounts: list[dict[str, Any]],
    next_token: Optional[str] = None,
    budget_name: str = "monthly-cost",
    time_unit: str = "MONTHLY",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "BudgetPerformanceHistory": {
            "BudgetName": budget_name,
            "BudgetType": "COST",
            "TimeUnit": time_unit,
            "BudgetedAndActualAmountsList": amounts,
        }
    }
    if next_token is not None:
        body["NextToken"] = next_token
    return body


class TestNormalizeBudget:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (MARCH_1, dt.datetime(2024, 3, 1, tzinfo=dt.UTC)),
            (1709251200.5, dt.datetime(2024, 3, 1, 0, 0, 0, 500000, tzinfo=dt.UTC)),
            ("2024-03-01T00:00:00Z", dt.datetime(2024, 3, 1, tzinfo=dt.UTC)),
            (None, None),
            ("not-a-date", None),
        ],
    )
    def test_timestamps_are_parsed_from_the_json_protocols_epoch_seconds(self, value: Any, expected: Any) -> None:
        assert normalize_budget({"LastUpdatedTime": value})["last_updated_time"] == expected


class TestErrorClassification:
    def test_the_error_type_header_wins_over_the_body(self) -> None:
        response = make_response(
            400,
            {"message": "nope"},
            headers={"x-amzn-ErrorType": "AccessDeniedException:http://internal.amazon.com/coral/"},
        )

        assert str(error_for_response(response)) == "AWS Budgets request failed: AccessDeniedException - nope"

    def test_a_non_json_error_body_still_produces_a_usable_message(self) -> None:
        response = requests.Response()
        response.status_code = 503
        response._content = b"<html>gateway</html>"

        assert "HTTP 503" in str(error_for_response(response))


class TestSendOperation:
    def test_throttled_calls_are_retried_until_they_succeed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without_retry_backoff(monkeypatch)
        session = mock.MagicMock(spec=requests.Session)
        session.post.side_effect = [
            make_response(400, {"__type": "ThrottlingException", "message": "slow down"}),
            make_response(200, {"Budgets": []}),
        ]

        body = send_operation(session, aws_budgets.Credentials("k", "s"), "DescribeBudgets", {})

        assert body == {"Budgets": []}
        assert session.post.call_count == 2

    def test_permanent_errors_are_raised_without_retrying(self, monkeypatch: pytest.MonkeyPatch) -> None:
        without_retry_backoff(monkeypatch)
        session = mock.MagicMock(spec=requests.Session)
        session.post.return_value = make_response(400, {"__type": "AccessDeniedException", "message": "denied"})

        with pytest.raises(AwsBudgetsError):
            send_operation(session, aws_budgets.Credentials("k", "s"), "DescribeBudgets", {})

        assert session.post.call_count == 1


IDENTITY_XML = """<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <GetCallerIdentityResult>
    <Arn>arn:aws:iam::123456789012:user/finops</Arn>
    <UserId>AIDAEXAMPLE</UserId>
    <Account>123456789012</Account>
  </GetCallerIdentityResult>
</GetCallerIdentityResponse>"""

STS_ERROR_XML = """<ErrorResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <Error>
    <Type>Sender</Type>
    <Code>InvalidClientTokenId</Code>
    <Message>The security token included in the request is invalid.</Message>
  </Error>
</ErrorResponse>"""


class TestFetchAccountId:
    def test_the_account_id_is_read_from_the_signed_sts_call(self) -> None:
        session = mock.MagicMock(spec=requests.Session)
        session.post.return_value = make_xml_response(200, IDENTITY_XML)

        assert fetch_account_id(session, aws_budgets.Credentials("AKIAEXAMPLE", "secret")) == ACCOUNT_ID
        assert session.post.call_args[0][0] == "https://sts.amazonaws.com/"
        assert session.post.call_args[1]["data"] == b"Action=GetCallerIdentity&Version=2011-06-15"
        assert session.post.call_args[1]["headers"]["Authorization"].startswith(
            "AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/"
        )

    def test_an_sts_error_surfaces_the_aws_code_so_the_source_can_map_it(self) -> None:
        session = mock.MagicMock(spec=requests.Session)
        session.post.return_value = make_xml_response(403, STS_ERROR_XML)

        with pytest.raises(AwsBudgetsError) as error:
            fetch_account_id(session, aws_budgets.Credentials("k", "s"))

        assert str(error.value).startswith("AWS STS request failed: InvalidClientTokenId - ")

    @pytest.mark.parametrize(
        "body",
        [
            "<GetCallerIdentityResponse><GetCallerIdentityResult><Arn>arn</Arn></GetCallerIdentityResult></GetCallerIdentityResponse>",
            "<GetCallerIdentityResponse><GetCallerIdentityResult><Account>12345</Account></GetCallerIdentityResult></GetCallerIdentityResponse>",
            "not xml at all",
        ],
    )
    def test_a_response_without_a_usable_account_id_fails_loudly(self, body: str) -> None:
        # Every Budgets operation requires the account id, so guessing one would produce a
        # confusing NotFoundException much later in the sync.
        session = mock.MagicMock(spec=requests.Session)
        session.post.return_value = make_xml_response(200, body)

        with pytest.raises(AwsBudgetsError):
            fetch_account_id(session, aws_budgets.Credentials("k", "s"))


class TestResolveHistoryWindow:
    NOW = dt.datetime(2024, 6, 1, 12, 0, tzinfo=dt.UTC)

    @pytest.mark.parametrize(
        "watermark",
        ["2024-05-20", "2024-05-20T00:00:00Z", dt.date(2024, 5, 20), dt.datetime(2024, 5, 20, tzinfo=dt.UTC)],
    )
    def test_incremental_rewinds_behind_the_watermark_to_re_read_restated_spend(self, watermark: Any) -> None:
        assert resolve_history_window(True, watermark, self.NOW).start == dt.datetime(2024, 5, 13, tzinfo=dt.UTC)


class TestResumePosition:
    BUDGETS = [
        BudgetRef(name="a", time_unit="MONTHLY"),
        BudgetRef(name="b", time_unit="MONTHLY"),
        BudgetRef(name="c", time_unit="DAILY"),
    ]

    @pytest.mark.parametrize(
        "resume",
        [None, AwsBudgetsResumeConfig(), AwsBudgetsResumeConfig(next_token="tok", budget_name="deleted")],
    )
    def test_anything_we_cannot_place_restarts_the_fan_out(self, resume: Optional[AwsBudgetsResumeConfig]) -> None:
        # A budget deleted since the last attempt must not silently skip the budgets before it.
        assert resume_position(self.BUDGETS, resume) == (0, None)


class TestGetBudgetRows:
    def _run(
        self, responses: list[Any], manager: FakeResumeManager
    ) -> tuple[list[list[dict[str, Any]]], mock.MagicMock]:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(aws_budgets, "send_operation", side_effect=responses) as send,
        ):
            batches = list(
                get_rows(
                    credentials=CREDENTIALS,
                    endpoint="budgets",
                    resumable_source_manager=manager,
                    should_use_incremental_field=False,
                    db_incremental_field_last_value=None,
                    logger=LOGGER,
                )
            )
        return batches, send

    @pytest.mark.parametrize("code", ["ExpiredNextTokenException", "InvalidNextTokenException"])
    def test_a_stale_saved_token_restarts_the_walk_rather_than_failing_the_job(self, code: str) -> None:
        manager = FakeResumeManager(AwsBudgetsResumeConfig(next_token="stale"))

        batches, send = self._run(
            [
                AwsBudgetsError(f"AWS Budgets request failed: {code} - gone"),
                budgets_page([{"BudgetName": "a"}]),
            ],
            manager,
        )

        assert [row["budget_name"] for batch in batches for row in batch] == ["a"]
        assert "NextToken" not in send.call_args_list[1][0][3]

    def test_a_stale_token_error_on_a_fresh_walk_is_not_swallowed(self) -> None:
        # Without a saved token the error means something else is wrong; retrying from scratch
        # would loop forever.
        with pytest.raises(AwsBudgetsError):
            self._run(
                [AwsBudgetsError("AWS Budgets request failed: InvalidNextTokenException - gone")], FakeResumeManager()
            )


class TestGetFanoutRows:
    @pytest.fixture(autouse=True)
    def _frozen_clock(self):
        with time_machine.travel("2024-06-01T12:00:00Z", tick=False):
            yield

    LISTED = budgets_page(
        [
            {"BudgetName": "monthly-cost", "TimeUnit": "MONTHLY"},
            {"BudgetName": "yearly-cost", "TimeUnit": "ANNUALLY"},
            {"BudgetName": "daily-usage", "TimeUnit": "DAILY"},
        ]
    )

    def _run(
        self,
        responses: list[Any],
        manager: FakeResumeManager,
        endpoint: str = "budget_performance_history",
        should_use_incremental_field: bool = False,
        db_incremental_field_last_value: Any = None,
    ) -> tuple[list[list[dict[str, Any]]], mock.MagicMock]:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(aws_budgets, "send_operation", side_effect=responses) as send,
        ):
            batches = list(
                get_rows(
                    credentials=CREDENTIALS,
                    endpoint=endpoint,
                    resumable_source_manager=manager,
                    should_use_incremental_field=should_use_incremental_field,
                    db_incremental_field_last_value=db_incremental_field_last_value,
                    logger=LOGGER,
                )
            )
        return batches, send

    def test_notifications_are_requested_for_every_budget_and_carry_no_time_period(self) -> None:
        _, send = self._run(
            [self.LISTED, {"Notifications": []}, {"Notifications": []}, {"Notifications": []}],
            FakeResumeManager(),
            endpoint="notifications",
        )

        requested = [call[0][3]["BudgetName"] for call in send.call_args_list[1:]]
        assert requested == ["monthly-cost", "yearly-cost", "daily-usage"]
        assert all("TimePeriod" not in call[0][3] for call in send.call_args_list[1:])

    def test_resuming_picks_up_at_the_saved_budget_and_page(self) -> None:
        manager = FakeResumeManager(AwsBudgetsResumeConfig(next_token="page-9", budget_name="daily-usage"))

        _, send = self._run([self.LISTED, history_page([], budget_name="daily-usage")], manager)

        assert [call[0][3]["BudgetName"] for call in send.call_args_list[1:]] == ["daily-usage"]
        assert send.call_args_list[1][0][3]["NextToken"] == "page-9"

    @pytest.mark.parametrize("code", ["NotFoundException", "BillingViewHealthStatusException"])
    def test_a_budget_aws_cannot_report_on_is_skipped_without_failing_the_sync(self, code: str) -> None:
        batches, send = self._run(
            [
                self.LISTED,
                AwsBudgetsError(f"AWS Budgets request failed: {code} - nope"),
                history_page(
                    [
                        {
                            "BudgetedAmount": {"Amount": "5", "Unit": "USD"},
                            "ActualAmount": {"Amount": "1", "Unit": "USD"},
                            "TimePeriod": {"Start": MARCH_1, "End": APRIL_1},
                        }
                    ],
                    budget_name="daily-usage",
                ),
            ],
            FakeResumeManager(),
        )

        assert [row["budget_name"] for batch in batches for row in batch] == ["daily-usage"]
        assert send.call_count == 3

    def test_a_denial_mid_fan_out_still_fails_the_sync(self) -> None:
        # Skipping it would silently produce a table missing most of its rows.
        with pytest.raises(AwsBudgetsError):
            self._run(
                [self.LISTED, AwsBudgetsError("AWS Budgets request failed: AccessDeniedException - denied")],
                FakeResumeManager(),
            )

    def test_an_account_with_no_eligible_budgets_makes_no_further_requests(self) -> None:
        manager = FakeResumeManager()

        batches, send = self._run([budgets_page([{"BudgetName": "yearly", "TimeUnit": "ANNUALLY"}])], manager)

        assert batches == []
        assert send.call_count == 1
        assert manager.cleared is True


ACTION_A = "11111111-1111-1111-1111-111111111111"
ACTION_B = "22222222-2222-2222-2222-222222222222"
ACTION_Z = "99999999-9999-9999-9999-999999999999"


def action_history(
    timestamp: int, event_type: str, status: str, action_id: str = ACTION_A, budget_name: str = "daily-usage"
) -> dict[str, Any]:
    return {
        "Timestamp": timestamp,
        "EventType": event_type,
        "Status": status,
        "ActionHistoryDetails": {
            "Message": f"{event_type} {status}",
            "Action": {
                "ActionId": action_id,
                "BudgetName": budget_name,
                "NotificationType": "ACTUAL",
                "ActionType": "APPLY_IAM_POLICY",
                "ActionThreshold": {"ActionThresholdValue": 80.0, "ActionThresholdType": "PERCENTAGE"},
                "Definition": {"IamActionDefinition": {"PolicyArn": "arn:aws:iam::aws:policy/Deny", "Roles": ["r"]}},
                "ExecutionRoleArn": "arn:aws:iam::123456789012:role/budgets-action",
                "ApprovalModel": "MANUAL",
                "Status": status,
                "Subscribers": [{"SubscriptionType": "EMAIL", "Address": "ops@example.com"}],
            },
        },
    }


STS_IDENTITY = (
    "<GetCallerIdentityResponse><GetCallerIdentityResult>"
    f"<Account>{ACCOUNT_ID}</Account>"
    "</GetCallerIdentityResult></GetCallerIdentityResponse>"
).encode()

# Listed out of order: the walk sorts by budget name, so `daily-usage` comes first.
ACTION_LISTING: dict[Optional[str], dict[str, Any]] = {
    None: {"Actions": [{"ActionId": ACTION_B, "BudgetName": "monthly-cost"}], "NextToken": "actions-2"},
    "actions-2": {"Actions": [{"ActionId": ACTION_A, "BudgetName": "daily-usage"}]},
}

ACTION_HISTORIES: dict[tuple[str, Optional[str]], ScriptedResponse] = {
    (ACTION_A, None): ScriptedResponse(
        json={"ActionHistories": [action_history(MARCH_1, "CREATE_ACTION", "STANDBY")], "NextToken": "history-2"}
    ),
    (ACTION_A, "history-2"): ScriptedResponse(
        json={"ActionHistories": [action_history(APRIL_1, "EXECUTE_ACTION", "EXECUTION_SUCCESS")]}
    ),
    (ACTION_B, None): ScriptedResponse(json={"ActionHistories": []}),
}


def budgets_vendor(
    listing: dict[Optional[str], dict[str, Any]],
    histories: dict[tuple[str, Optional[str]], ScriptedResponse],
) -> Callable[[RecordedRequest], ScriptedResponse]:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if "x-amz-target" not in request.headers:
            return ScriptedResponse(body=STS_IDENTITY)
        payload = request.json()
        operation = request.headers["x-amz-target"].rsplit(".", 1)[-1]
        if operation == "DescribeBudgetActionsForAccount":
            return ScriptedResponse(json=listing[payload.get("NextToken")])
        assert operation == "DescribeBudgetActionHistories"
        return histories[(payload["ActionId"], payload.get("NextToken"))]

    return respond


def history_requests(result: DriveResult) -> list[tuple[str, str, Optional[str]]]:
    return [
        (body["BudgetName"], body["ActionId"], body.get("NextToken"))
        for request in result.requests
        if request.headers.get("x-amz-target", "").endswith(".DescribeBudgetActionHistories")
        for body in [request.json()]
    ]


def action_histories_config() -> AwsBudgetsSourceConfig:
    return AwsBudgetsSourceConfig.from_dict(
        {"aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "example-secret"}
    )


def run_action_histories(
    histories: dict[tuple[str, Optional[str]], ScriptedResponse] = ACTION_HISTORIES,
    resume_state: Optional[AwsBudgetsResumeConfig] = None,
) -> DriveResult:
    return SourceDriver(AwsBudgetsSource(), action_histories_config()).run(
        "budget_action_histories", budgets_vendor(ACTION_LISTING, histories), resume_state=resume_state
    )


class TestActionHistories:
    def test_every_action_is_walked_in_sorted_order_with_each_cursor_committed_with_its_page(self) -> None:
        result = run_action_histories()

        assert result.raised is None
        assert history_requests(result) == [
            ("daily-usage", ACTION_A, None),
            ("daily-usage", ACTION_A, "history-2"),
            ("monthly-cost", ACTION_B, None),
        ]
        assert all(
            "TimePeriod" not in request.json() for request in result.requests if "x-amz-target" in request.headers
        )
        # The last cursor marks the last action complete, so a hand-off after the final page
        # reads nothing again on a table that a resumed full refresh appends to.
        assert result.committed_states == [
            AwsBudgetsResumeConfig(next_token="history-2", budget_name="daily-usage", action_id=ACTION_A),
            AwsBudgetsResumeConfig(budget_name="daily-usage", action_id=ACTION_A, action_complete=True),
            AwsBudgetsResumeConfig(budget_name="monthly-cost", action_id=ACTION_B, action_complete=True),
        ]
        assert result.final_state is None
        assert result.rows[1] == {
            "budget_name": "daily-usage",
            "action_id": ACTION_A,
            "timestamp": dt.datetime(2024, 4, 1, tzinfo=dt.UTC),
            "event_type": "EXECUTE_ACTION",
            "status": "EXECUTION_SUCCESS",
            "message": "EXECUTE_ACTION EXECUTION_SUCCESS",
            "action_type": "APPLY_IAM_POLICY",
            "notification_type": "ACTUAL",
            "action_threshold_value": 80.0,
            "action_threshold_type": "PERCENTAGE",
            "definition": {"IamActionDefinition": {"PolicyArn": "arn:aws:iam::aws:policy/Deny", "Roles": ["r"]}},
            "execution_role_arn": "arn:aws:iam::123456789012:role/budgets-action",
            "approval_model": "MANUAL",
            "action_status": "EXECUTION_SUCCESS",
            "subscribers": [{"SubscriptionType": "EMAIL", "Address": "ops@example.com"}],
        }

    @pytest.mark.parametrize(
        "resume_state,expected",
        [
            (
                AwsBudgetsResumeConfig(next_token="history-2", budget_name="daily-usage", action_id=ACTION_A),
                [("daily-usage", ACTION_A, "history-2"), ("monthly-cost", ACTION_B, None)],
            ),
            (
                AwsBudgetsResumeConfig(budget_name="daily-usage", action_id=ACTION_A, action_complete=True),
                [("monthly-cost", ACTION_B, None)],
            ),
            # An action deleted between attempts: the walk continues after its place, never before it.
            (
                AwsBudgetsResumeConfig(next_token="history-9", budget_name="daily-usage", action_id=ACTION_Z),
                [("monthly-cost", ACTION_B, None)],
            ),
            (
                AwsBudgetsResumeConfig(budget_name="zzz-deleted", action_id=ACTION_A, action_complete=True),
                [],
            ),
            # A cursor without an action, as the budget fan-outs save, starts the walk at the beginning.
            (
                AwsBudgetsResumeConfig(next_token="page-9", budget_name="daily-usage"),
                [
                    ("daily-usage", ACTION_A, None),
                    ("daily-usage", ACTION_A, "history-2"),
                    ("monthly-cost", ACTION_B, None),
                ],
            ),
        ],
    )
    def test_a_resume_continues_after_the_saved_action_and_page(
        self, resume_state: AwsBudgetsResumeConfig, expected: list[tuple[str, str, Optional[str]]]
    ) -> None:
        result = run_action_histories(
            {**ACTION_HISTORIES, (ACTION_A, "history-2"): ScriptedResponse(json={"ActionHistories": []})},
            resume_state=resume_state,
        )

        assert result.raised is None
        assert history_requests(result) == expected

    def test_a_long_action_listing_reaches_a_safe_point_after_each_page(self) -> None:
        page_count = 5
        listing: dict[Optional[str], dict[str, Any]] = {}
        for page in range(page_count):
            body: dict[str, Any] = {"Actions": [{"ActionId": f"{page:036d}", "BudgetName": "monthly-cost"}]}
            if page + 1 < page_count:
                body["NextToken"] = f"actions-{page + 1}"
            listing[None if page == 0 else f"actions-{page}"] = body
        histories: dict[tuple[str, Optional[str]], ScriptedResponse] = {
            (f"{page:036d}", None): ScriptedResponse(json={"ActionHistories": []}) for page in range(page_count)
        }

        source = AwsBudgetsSource()
        inputs = source_inputs("budget_action_histories")
        manager = source.get_resumable_source_manager(inputs)
        with (
            scripted_network(budgets_vendor(listing, histories)) as network,
            activate_safe_point(network.note_progress, covers_framework_checkpoints=False),
        ):
            response = source.source_for_pipeline(action_histories_config(), manager, inputs)
            items = response.items()
            assert isinstance(items, Iterator)
            assert list(items) == []
            assert len(network.requests_log) == 1 + 2 * page_count
            assert network.longest_run_without_progress <= 3

    def test_an_action_deleted_after_listing_is_skipped_and_marked_complete(self) -> None:
        not_found = ScriptedResponse(status=400, json={"__type": "NotFoundException", "message": "gone"})

        result = run_action_histories({**ACTION_HISTORIES, (ACTION_A, None): not_found})

        assert result.raised is None
        assert result.rows == []
        assert history_requests(result) == [("daily-usage", ACTION_A, None), ("monthly-cost", ACTION_B, None)]
        assert result.committed_states[0] == AwsBudgetsResumeConfig(
            budget_name="daily-usage", action_id=ACTION_A, action_complete=True
        )

    @pytest.mark.parametrize("code", ["ExpiredNextTokenException", "InvalidNextTokenException"])
    def test_a_stale_saved_token_skips_the_rest_of_the_action_without_reading_it_again(self, code: str) -> None:
        stale = ScriptedResponse(status=400, json={"__type": code, "message": "token is no longer valid"})

        result = run_action_histories(
            {**ACTION_HISTORIES, (ACTION_A, "history-2"): stale},
            resume_state=AwsBudgetsResumeConfig(next_token="history-2", budget_name="daily-usage", action_id=ACTION_A),
        )

        assert result.raised is None
        assert result.rows == []
        assert history_requests(result) == [("daily-usage", ACTION_A, "history-2"), ("monthly-cost", ACTION_B, None)]
        assert (
            AwsBudgetsResumeConfig(budget_name="daily-usage", action_id=ACTION_A, action_complete=True)
            in result.committed_states
        )


class TestValidateCredentials:
    def test_missing_credentials_short_circuit_without_a_request(self) -> None:
        config = AwsBudgetsSourceConfig.from_dict({"aws_access_key_id": "", "aws_secret_access_key": "secret"})
        with mock.patch.object(aws_budgets, "fetch_account_id") as fetch:
            assert AwsBudgetsSource().validate_credentials(config, team_id=1) == (
                False,
                "Enter both an AWS access key ID and a secret access key.",
            )

        fetch.assert_not_called()

    def test_a_successful_probe_validates(self) -> None:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(aws_budgets, "send_operation", return_value=budgets_page([])) as send,
        ):
            assert validate_credentials(CREDENTIALS) == (True, None)

        assert send.call_args[0][2] == "DescribeBudgets"

    def test_a_rejected_key_is_reported_with_the_aws_code(self) -> None:
        error = AwsBudgetsError("AWS STS request failed: InvalidClientTokenId - bad key")

        with mock.patch.object(aws_budgets, "fetch_account_id", side_effect=error):
            assert validate_credentials(CREDENTIALS) == (False, str(error))

    def test_a_genuine_key_without_budgets_permissions_can_still_connect(self) -> None:
        # Per-table access is reported in the schema picker; blocking source creation would stop a
        # user who only wants the tables their key can read.
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(
                aws_budgets,
                "send_operation",
                side_effect=AwsBudgetsError("AWS Budgets request failed: AccessDeniedException - denied"),
            ),
        ):
            assert validate_credentials(CREDENTIALS) == (True, None)

    def test_a_denial_for_a_named_schema_is_reported(self) -> None:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(
                aws_budgets,
                "send_operation",
                side_effect=AwsBudgetsError("AWS Budgets request failed: AccessDeniedException - denied"),
            ),
        ):
            valid, reason = validate_credentials(CREDENTIALS, schema_name="budgets")

        assert valid is False
        assert reason == "The connected IAM user or role is not allowed to read this table"

    def test_a_transport_failure_does_not_leak_internals(self) -> None:
        with mock.patch.object(aws_budgets, "fetch_account_id", side_effect=requests.ConnectionError("boom")):
            assert validate_credentials(CREDENTIALS) == (
                False,
                "Could not reach AWS to check these credentials. Please try again.",
            )


class TestProbeEndpointPermissions:
    def test_reachable_endpoints_report_no_reason(self) -> None:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(
                aws_budgets,
                "send_operation",
                side_effect=lambda *args, **kwargs: budgets_page([{"BudgetName": "a", "TimeUnit": "MONTHLY"}]),
            ),
        ):
            reasons = probe_endpoint_permissions(CREDENTIALS, ["budgets", "notifications"])

        assert reasons == {"budgets": None, "notifications": None}

    def test_a_denied_endpoint_names_the_problem(self) -> None:
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(
                aws_budgets,
                "send_operation",
                side_effect=AwsBudgetsError("AWS Budgets request failed: AccessDeniedException - denied"),
            ),
        ):
            reasons = probe_endpoint_permissions(CREDENTIALS, ["budgets"])

        assert reasons == {"budgets": "The connected IAM user or role is not allowed to read this table"}

    def test_a_denied_action_history_call_names_the_problem(self) -> None:
        # Listing actions and reading their history are separate IAM actions.
        def respond(_session: Any, _credentials: Any, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            if operation == "DescribeBudgetActionsForAccount":
                return {"Actions": [{"ActionId": ACTION_A, "BudgetName": "monthly-cost"}]}
            assert payload["ActionId"] == ACTION_A
            raise AwsBudgetsError("AWS Budgets request failed: AccessDeniedException - denied")

        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(aws_budgets, "send_operation", side_effect=respond),
        ):
            reasons = probe_endpoint_permissions(CREDENTIALS, ["budget_action_histories"])

        assert reasons == {
            "budget_action_histories": "The connected IAM user or role is not allowed to read this table"
        }

    @pytest.mark.parametrize(
        "failure",
        [
            AwsBudgetsError("AWS Budgets request failed: ThrottlingException - slow down"),
            requests.ConnectionError("boom"),
        ],
    )
    def test_a_blip_leaves_the_endpoint_reported_as_reachable(self, failure: Exception) -> None:
        # Otherwise a throttle would hide tables from the schema picker.
        with (
            mock.patch.object(aws_budgets, "fetch_account_id", return_value=ACCOUNT_ID),
            mock.patch.object(aws_budgets, "send_operation", side_effect=failure),
        ):
            assert probe_endpoint_permissions(CREDENTIALS, ["budgets"]) == {"budgets": None}

    def test_credentials_aws_will_not_identify_leave_every_endpoint_unjudged(self) -> None:
        with mock.patch.object(aws_budgets, "fetch_account_id", side_effect=requests.ConnectionError("boom")):
            assert probe_endpoint_permissions(CREDENTIALS, ["budgets", "notifications"]) == {
                "budgets": None,
                "notifications": None,
            }
