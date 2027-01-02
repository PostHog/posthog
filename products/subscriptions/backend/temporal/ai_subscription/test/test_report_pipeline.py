import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Optional

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings

from parameterized import parameterized
from rest_framework.exceptions import APIException

from posthog.hogql.errors import ExposedHogQLError, InternalHogQLError, QueryError, ResolutionError

from posthog.errors import ExposedCHQueryError
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded, ClickHouseQueryTimeOut
from posthog.ph_client import PH_EU_HOST, PH_US_HOST

from products.subscriptions.backend.facade.contracts import PromptRejectedError
from products.subscriptions.backend.logic.report_text import ReportDocument, ReportLinkItem, ReportText, ReportTextItem
from products.subscriptions.backend.models.subscription import AIQueryPlanStatus
from products.subscriptions.backend.temporal.ai_subscription.charts import (
    ChartFailureReason,
    ChartRenderFailure,
    RenderedChart,
    ValidatedChart,
)
from products.subscriptions.backend.temporal.ai_subscription.report_pipeline import (
    _MAX_CONCURRENT_STEPS,
    QUERY_FAILED_PREFIX,
    QUERY_RETURNED_NO_ROWS,
    SLOT_NO_DATA,
    SLOT_NOT_COMPUTED,
    WINDOW_TOKEN_HINT,
    AiReportStageError,
    PlanExecution,
    QueryStepDiagnostic,
    StepValues,
    _all_queries_failed_notice,
    _arequest_hogql_fix,
    _fill_report_template,
    _plan_to_freeze,
    _run_steps,
    _slot_text,
    generate_ai_report,
)
from products.subscriptions.backend.temporal.ai_subscription.schemas import (
    MAX_CHARTS_PER_REPORT,
    EnrichedPromptSpec,
    HogQLFix,
    QueryPlan,
    QueryPlanStep,
    ReportTemplate,
    SlotBinding,
    StepChart,
)
from products.subscriptions.backend.temporal.ai_subscription.spec_generator import (
    AI_QUERY_PLAN_VERSION,
    ReportWindow,
    StoredPlanInvalidError,
    ai_subscription_llm_tracing,
)
from products.subscriptions.backend.temporal.types import safe_error_message, safe_query_error_details

from ee.hogai.context.insight.query_executor import FormattedQueryResult
from ee.hogai.llm import MaxCallbackHandler
from ee.hogai.tool_errors import MaxToolRetryableError

_RP = "products.subscriptions.backend.temporal.ai_subscription.report_pipeline"
_SG = "products.subscriptions.backend.temporal.ai_subscription.spec_generator"
_SG = "products.subscriptions.backend.temporal.ai_subscription.spec_generator"
# slo_operation emits through posthoganalytics.capture; patch that boundary to inspect the SLO events.
_SLO_CAPTURE = "posthog.slo.events.posthoganalytics.capture"

_WINDOW_END = datetime(2026, 6, 29, 16, 0, tzinfo=UTC)
_RESPONSE: dict = {"results": [[1]], "columns": ["count()"]}
_EMPTY_RESPONSE: dict = {"results": [], "columns": ["count()"]}


@pytest.fixture(autouse=True)
def _charts_flag_on():
    with patch(f"{_RP}.charts_enabled", return_value=True):
        yield


def _test_window() -> ReportWindow:
    return ReportWindow(start=_WINDOW_END - timedelta(days=1), end=_WINDOW_END)


_ALL_FAILED_RUN = PlanExecution(
    rendered=["### s0\n\n_Query failed to run (ExposedHogQLError)_"],
    failed_count=1,
    diagnostics=[QueryStepDiagnostic("s0", "SELECT bad", False, "ExposedHogQLError")],
    charts=[],
)
_OK_RUN = PlanExecution(
    rendered=["### s\n\nok"],
    failed_count=0,
    diagnostics=[QueryStepDiagnostic("s", "SELECT count() FROM events", True, None)],
    charts=[],
)
_NO_ROWS_STEP = f"### s0\n\n_{QUERY_RETURNED_NO_ROWS}._"
_FAILED_STEP = f"### s1\n\n_{QUERY_FAILED_PREFIX} — metric not computed, not empty data._"
_NO_ROWS_RUN = PlanExecution(
    rendered=[_NO_ROWS_STEP],
    failed_count=0,
    diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
    charts=[],
    no_rows_count=1,
)


def _spec(steps: int = 1) -> EnrichedPromptSpec:
    return EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(
            overall_intent="i",
            steps=[QueryPlanStep(description=f"s{n}", hogql="SELECT 1") for n in range(steps)],
        ),
    )


def _spec_with_window_placeholder() -> EnrichedPromptSpec:
    return EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(
            overall_intent="i",
            steps=[QueryPlanStep(description="s0", hogql="SELECT count() FROM events WHERE {{date_range}}")],
        ),
        relevant_events=["export created"],
    )


def _wrap(
    outer: BaseException, *, cause: BaseException | None = None, context: BaseException | None = None
) -> BaseException:
    if cause is not None:
        outer.__cause__ = cause
    if context is not None:
        outer.__context__ = context
    return outer


@pytest.mark.parametrize(
    "exc,expected",
    [
        (
            ClickHouseQueryMemoryLimitExceeded(),
            {
                "type": "ClickHouseQueryMemoryLimitExceeded",
                "code": ClickHouseQueryMemoryLimitExceeded.default_code,
                "message": ClickHouseQueryMemoryLimitExceeded.default_detail,
            },
        ),
        (
            ClickHouseQueryTimeOut(),
            {
                "type": "ClickHouseQueryTimeOut",
                "code": ClickHouseQueryTimeOut.default_code,
                "message": ClickHouseQueryTimeOut.default_detail,
            },
        ),
        (ResolutionError("Database is not set"), None),
        (
            QueryError("Unknown field: signups"),
            {"type": "QueryError", "code": "hogql_query_error", "message": "Unknown field: signups"},
        ),
        (
            ExposedHogQLError("Unable to resolve field 'operaton'"),
            {
                "type": "ExposedHogQLError",
                "code": "hogql_error",
                "message": "Unable to resolve field 'operaton'",
            },
        ),
        (
            ExposedCHQueryError("Invalid aggregate", code_name="illegal_aggregation"),
            {
                "type": "ExposedCHQueryError",
                "code": "illegal_aggregation",
                "message": "Invalid aggregate",
            },
        ),
        (_wrap(Exception("outer"), cause=ResolutionError("Database is not set")), None),
        (
            _wrap(RuntimeError("outer"), context=ExposedHogQLError("Unknown field: revenue")),
            {"type": "ExposedHogQLError", "code": "hogql_error", "message": "Unknown field: revenue"},
        ),
        # Only explicitly marked API exceptions are safe. A generic one may carry team-scoped detail.
        (APIException("internal detail with a team-scoped id"), None),
    ],
)
def test_safe_query_error_details_matches_query_api(exc: BaseException, expected: dict[str, str] | None) -> None:
    assert safe_query_error_details(exc) == expected


def test_safe_query_error_details_uses_exception_safety_marker() -> None:
    class UserSafeQueryError(Exception):
        user_safe = True
        code_name = "safe_query_error"

    assert safe_query_error_details(UserSafeQueryError("Safe detail")) == {
        "type": "UserSafeQueryError",
        "code": "safe_query_error",
        "message": "Safe detail",
    }


def _slo_completed(capture_mock: MagicMock) -> dict:
    for call in capture_mock.call_args_list:
        if call.kwargs.get("event") == "slo_operation_completed":
            return call.kwargs["properties"]
    raise AssertionError("no slo_operation_completed event was captured")


async def test_user_none_raises_prompt_rejected() -> None:
    with pytest.raises(PromptRejectedError):
        await generate_ai_report(team=MagicMock(), user=None, prompt="x", window=_test_window())


@patch(f"{_RP}.build_enriched_prompt", side_effect=PromptRejectedError("empty"))
async def test_prompt_rejected_propagates_unwrapped(_mock_bep: object) -> None:
    # PromptRejectedError must NOT be wrapped as AiReportStageError — callers catch it by type.
    with pytest.raises(PromptRejectedError):
        await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="", window=_test_window())


@patch(f"{_RP}.build_enriched_prompt", side_effect=RuntimeError("planner boom"))
async def test_planner_failure_wrapped_with_stage(_mock_bep: object) -> None:
    with pytest.raises(AiReportStageError) as exc_info:
        await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())
    assert exc_info.value.stage == "planner"


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
@pytest.mark.parametrize("url_case", ["short", "large_enum", "oversized_url"])
async def test_successful_report_emits_slo_success(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, mock_capture: MagicMock, url_case: str
) -> None:
    source_urls: tuple[str, ...] = ("https://example.com/reports/weekly?view=traffic#pages",)
    expected_urls = list(source_urls)
    if url_case == "large_enum":
        source_urls = tuple(f"https://example.com/{index:03}/" + "a" * 2000 for index in range(100))
        expected_urls = list(source_urls[:29])
    elif url_case == "oversized_url":
        source_urls = ("https://example.com/" + "a" * 60000, *source_urls)
    mock_bep.return_value = _spec(steps=2)
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok", "### s1\n\nok"],
        failed_count=0,
        diagnostics=[
            QueryStepDiagnostic(description="s0", hogql="SELECT 1", ok=True, error_type=None),
            QueryStepDiagnostic(description="s1", hogql="SELECT 2", ok=True, error_type=None),
        ],
        charts=[],
        source_urls=source_urls,
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert result.markdown == "# Report"
    assert mock_chat.return_value.with_structured_output.call_args.kwargs["strict"] is True
    schema = mock_chat.return_value.with_structured_output.call_args.args[0]
    assert schema["$defs"]["ReportLinkItem"]["properties"]["url"]["enum"] == expected_urls
    props = _slo_completed(mock_capture)
    assert props["operation"] == "ai_subscription_prompt_generation"
    assert props["outcome"] == "success"
    assert props["degraded"] is False
    assert props["query_coverage"] == 1.0
    assert props["total_steps"] == 2


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_degraded_report_still_synthesizes(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, mock_capture: MagicMock
) -> None:
    # One step failed (failed_count=1) but the report still ships — graceful degradation.
    mock_bep.return_value = _spec(steps=1)
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\n_Query failed to run (ExposedHogQLError) — metric not computed, not empty data._"],
        failed_count=1,
        diagnostics=[
            QueryStepDiagnostic(description="s0", hogql="SELECT bad", ok=False, error_type="ExposedHogQLError")
        ],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Weekly report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    # Every query failed, so the delivered report leads with the deterministic failure notice
    # prepended to the synthesis output, not a bare confident-looking report.
    assert result.markdown == _all_queries_failed_notice(1) + "# Weekly report"
    # The failed step's generated HogQL + error type are surfaced for persistence/debugging.
    assert result.diagnostics == (
        QueryStepDiagnostic(description="s0", hogql="SELECT bad", ok=False, error_type="ExposedHogQLError"),
    )
    # A degraded-but-shipped report is an SLO success, tagged so the coverage signal survives.
    props = _slo_completed(mock_capture)
    assert props["outcome"] == "success"
    assert props["degraded"] is True
    assert props["failed_steps"] == 1
    assert props["query_coverage"] == 0.0


def _handler_trace_and_session(config: object) -> tuple[str, str]:
    assert isinstance(config, dict)
    (handler,) = config["callbacks"]
    assert isinstance(handler, MaxCallbackHandler)
    assert handler.trace_id is not None
    return str(handler.trace_id), handler.properties["$ai_session_id"]


@patch(_SLO_CAPTURE)
@patch(f"{_SG}.is_privacy_mode_enabled", return_value=False)
@patch(f"{_SG}.posthoganalytics.default_client", MagicMock(privacy_mode=False))
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_llm_calls_in_one_report_run_share_a_session_but_not_a_trace(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, _mock_privacy: MagicMock, _mock_capture: MagicMock
) -> None:
    team, user = MagicMock(id=7), MagicMock(distinct_id="user-1")
    planner_ids: list[tuple[str, str]] = []

    def _plan(**kwargs: object) -> EnrichedPromptSpec:
        _, config = ai_subscription_llm_tracing(team=team, user=user, stage="plan", trace_correlation_id=None)
        planner_ids.append(_handler_trace_and_session(config))
        return _spec(steps=1)

    mock_bep.side_effect = _plan
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic(description="s0", hogql="SELECT 1", ok=True, error_type=None)],
        charts=[],
    )
    synthesis = mock_chat.return_value.with_structured_output.return_value
    synthesis.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    for _ in range(2):
        await generate_ai_report(team=team, user=user, prompt="x", window=_test_window())

    synthesis_ids = [_handler_trace_and_session(call.kwargs["config"]) for call in synthesis.invoke.call_args_list]
    run_ids = list(zip(planner_ids, synthesis_ids))
    # AI credit billing joins each generation to every $ai_trace with its trace ID, so a shared trace ID
    # bills the run once per LLM call.
    trace_ids = [trace_id for run in run_ids for trace_id, _ in run]
    assert len(set(trace_ids)) == len(trace_ids) == 4
    sessions_per_run = [{session_id for _, session_id in run} for run in run_ids]
    assert [len(sessions) for sessions in sessions_per_run] == [1, 1]
    assert sessions_per_run[0] != sessions_per_run[1]


@parameterized.expand(
    [
        ("manage_link_shown", True, True),
        ("manage_link_hidden", False, False),
    ]
)
def test_the_all_failed_notice_only_points_at_a_manage_link_that_ships(
    _name: str, include_manage_link: bool, expects_recovery: bool
) -> None:
    # Without the gate the notice sends recipients to a manage control the delivered message does
    # not contain, on every channel at once.
    notice = _all_queries_failed_notice(2, include_manage_link=include_manage_link)

    assert "all 2 queries the assistant wrote failed to run" in notice
    assert ("Manage subscription link" in notice) is expects_recovery


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_synthesis_failure_wrapped_with_stage(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, mock_capture: MagicMock
) -> None:
    mock_bep.return_value = _spec(steps=1)
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic(description="s0", hogql="SELECT 1", ok=True, error_type=None)],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.side_effect = RuntimeError("synth boom")

    with pytest.raises(AiReportStageError) as exc_info:
        await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())
    assert exc_info.value.stage == "synthesis"
    # A raised stage error burns the SLO error budget.
    assert _slo_completed(mock_capture)["outcome"] == "failure"


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.build_enriched_prompt", side_effect=PromptRejectedError("empty"))
async def test_prompt_rejected_marks_slo_success_not_failure(_mock_bep: MagicMock, mock_capture: MagicMock) -> None:
    # A rejected prompt is the input guard working — it must not count against the error budget.
    with pytest.raises(PromptRejectedError):
        await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="", window=_test_window())
    props = _slo_completed(mock_capture)
    assert props["outcome"] == "success"
    assert props["rejected"] is True


@patch(f"{_RP}.MaxChatOpenAI")
async def test_request_hogql_fix_returns_fixed_query(mock_chat: MagicMock) -> None:
    structured = mock_chat.return_value.with_structured_output.return_value
    structured.invoke.return_value = HogQLFix(fixed_hogql="SELECT 2")
    result = await _arequest_hogql_fix(
        original_hogql="SELECT 1",
        error_message="boom",
        step_description="d",
        context_blob="c",
        team=MagicMock(),
        user=MagicMock(),
        trace_correlation_id=None,
    )
    assert result == "SELECT 2"


@patch(f"{_RP}.MaxChatOpenAI")
async def test_request_hogql_fix_returns_none_on_wrong_type(mock_chat: MagicMock) -> None:
    structured = mock_chat.return_value.with_structured_output.return_value
    structured.invoke.return_value = "not a HogQLFix"
    result = await _arequest_hogql_fix(
        original_hogql="SELECT 1",
        error_message="boom",
        step_description="d",
        context_blob="c",
        team=MagicMock(),
        user=MagicMock(),
        trace_correlation_id=None,
    )
    assert result is None


@pytest.mark.parametrize("org_privacy_mode", [False, True])
@patch("products.subscriptions.backend.temporal.ai_subscription.spec_generator.is_privacy_mode_enabled")
@patch("products.subscriptions.backend.temporal.ai_subscription.spec_generator.posthoganalytics.default_client")
@patch(f"{_RP}.MaxChatOpenAI")
async def test_request_hogql_fix_traces_call_as_billable_subscriptions_usage(
    mock_chat: MagicMock, mock_client: MagicMock, mock_privacy_mode: MagicMock, org_privacy_mode: bool
) -> None:
    mock_client.privacy_mode = False
    mock_privacy_mode.return_value = org_privacy_mode
    structured = mock_chat.return_value.with_structured_output.return_value
    structured.invoke.return_value = HogQLFix(fixed_hogql="SELECT 2")
    await _arequest_hogql_fix(
        original_hogql="SELECT 1",
        error_message="boom",
        step_description="d",
        context_blob="c",
        team=MagicMock(id=7),
        user=MagicMock(distinct_id="user-1"),
        trace_correlation_id=42,
    )

    assert mock_chat.call_args.kwargs["posthog_properties"]["ai_product"] == "subscriptions"
    (handler,) = structured.invoke.call_args.kwargs["config"]["callbacks"]
    assert isinstance(handler, MaxCallbackHandler)
    assert handler.privacy_mode is org_privacy_mode
    assert handler._groups["instance"] == settings.SITE_URL
    assert handler.properties == {
        "ai_product": "subscriptions",
        "feature": "ai_subscription",
        "stage": "query_fix",
        "subscription_id": 42,
        "team_id": 7,
    }


@pytest.mark.parametrize("region,expected_host", [("EU", PH_EU_HOST), ("US", PH_US_HOST)])
@patch(f"{_SG}.is_privacy_mode_enabled", return_value=False)
def test_cloud_subscription_traces_capture_to_the_deployment_region(
    _mock_privacy_mode: MagicMock, region: str, expected_host: str
) -> None:
    with (
        patch(f"{_SG}.is_cloud", return_value=True),
        patch(f"{_SG}.get_instance_region", return_value=region),
        patch(f"{_SG}.posthoganalytics.default_client", MagicMock(host=PH_US_HOST, privacy_mode=False)),
        patch.dict(f"{_SG}._regional_analytics_clients", clear=True),
    ):
        _, config = ai_subscription_llm_tracing(
            team=MagicMock(id=7), user=MagicMock(distinct_id="user-1"), stage="synthesis", trace_correlation_id=None
        )

    callbacks = config["callbacks"]
    assert isinstance(callbacks, list)
    (handler,) = callbacks
    assert isinstance(handler, MaxCallbackHandler)
    assert handler._ph_client.host == expected_host


@patch(f"{_RP}.resolve_prompt", return_value="Fix this query. Intent: {{{description}}} Error: {{{error}}}")
@patch(f"{_RP}.MaxChatOpenAI")
async def test_request_hogql_fix_grounds_prompt_in_project_schema(
    mock_chat: MagicMock, _mock_resolve: MagicMock
) -> None:
    # A schema-blind fixer just re-guesses the same wrong event/property name. resolve_prompt here
    # returns a team override with no {{{context_blob}}} placeholder — the schema must STILL reach the
    # fixer (injected in code, not the template), else override teams silently regress to schema-blind.
    structured = mock_chat.return_value.with_structured_output.return_value
    structured.invoke.return_value = HogQLFix(fixed_hogql="SELECT 2")
    await _arequest_hogql_fix(
        original_hogql="SELECT 1",
        error_message="Unable to resolve field: properties.made_up",
        step_description="d",
        context_blob="EVENTS: export_created (properties: file_size)",
        team=MagicMock(),
        user=MagicMock(),
        trace_correlation_id=None,
    )
    (messages,) = structured.invoke.call_args.args
    system_prompt = messages[0][1]
    assert "export_created (properties: file_size)" in system_prompt


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_non_retryable_error_degrades_to_placeholder(mock_executor_cls: MagicMock) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=RuntimeError("boom"))
    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )
    assert execution.failed_count == 1
    assert execution.no_rows_count == 0
    assert "Query failed to run" in execution.rendered[0]
    assert execution.diagnostics[0].ok is False
    assert execution.diagnostics[0].error_type == "RuntimeError"
    assert execution.diagnostics[0].hogql == "SELECT 1"


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_keeps_recipient_copy_generic_and_records_safe_query_error(
    mock_executor_cls: MagicMock,
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=ClickHouseQueryMemoryLimitExceeded())
    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )
    assert execution.failed_count == 1
    assert execution.rendered[0] == f"### s0\n\n_{QUERY_FAILED_PREFIX} — metric not computed, not empty data._"
    assert execution.diagnostics[0].error_type == "ClickHouseQueryMemoryLimitExceeded"
    assert execution.diagnostics[0].error_code == ClickHouseQueryMemoryLimitExceeded.default_code
    assert execution.diagnostics[0].human_readable_error == ClickHouseQueryMemoryLimitExceeded.default_detail


@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock, return_value=None)
async def test_run_steps_keeps_wrapped_error_out_of_recipient_copy_and_records_safe_query_error(
    mock_hogql_fix: AsyncMock, mock_executor_cls: MagicMock
) -> None:
    error = MaxToolRetryableError("Memory limit exceeded")
    error.__cause__ = ClickHouseQueryMemoryLimitExceeded()
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=error)

    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )

    assert execution.failed_count == 1
    assert execution.rendered[0] == f"### s0\n\n_{QUERY_FAILED_PREFIX} — metric not computed, not empty data._"
    assert execution.diagnostics[0].error_type == "MaxToolRetryableError"
    assert execution.diagnostics[0].error_code == ClickHouseQueryMemoryLimitExceeded.default_code
    assert execution.diagnostics[0].human_readable_error == ClickHouseQueryMemoryLimitExceeded.default_detail
    mock_hogql_fix.assert_awaited_once()


@pytest.mark.parametrize(
    "error,expected_code,expected_message",
    [
        pytest.param(
            MaxToolRetryableError(
                "Unable to resolve field: plan_name", error_type="validation", error_code="hogql_unresolved_field"
            ),
            "hogql_unresolved_field",
            "Unable to resolve field: plan_name",
            id="hogql_input_error",
        ),
        pytest.param(
            MaxToolRetryableError(
                "Cannot parse 'jane@example.com' as DateTime",
                error_type="validation",
                error_code="cannot_parse_datetime",
            ),
            "cannot_parse_datetime",
            "Cannot parse a date and time. Check your datetime values and their format.",
            id="clickhouse_rejection_uses_curated_text",
        ),
        pytest.param(
            MaxToolRetryableError("Code: 999. boom on host ch-1", error_type="internal", error_code="internal_error"),
            None,
            None,
            id="internal_error",
        ),
        pytest.param(MaxToolRetryableError("something failed"), None, None, id="no_error_code"),
        pytest.param(
            MaxToolRetryableError(
                "Code: 6. DB::Exception: Cannot parse 'jane@example.com' on ch-internal-3",
                error_type="internal",
                error_code="unhandled_dbexception",
            ),
            None,
            None,
            id="raw_unhandled_error_stays_generic",
        ),
        pytest.param(
            MaxToolRetryableError(
                "Unable to resolve field: plan_name", error_type="internal", error_code="hogql_unresolved_field"
            ),
            None,
            None,
            id="input_code_on_an_internal_error_stays_generic",
        ),
        pytest.param(
            MaxToolRetryableError(
                "Unknown table `plans\x00`.", error_type="validation", error_code="hogql_unknown_table"
            ),
            "hogql_unknown_table",
            "Unknown table `plans`.",
            id="nul_is_stripped",
        ),
    ],
)
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock, return_value=None)
async def test_run_steps_records_owner_safe_reason_for_an_async_query_failure(
    mock_hogql_fix: AsyncMock,
    mock_executor_cls: MagicMock,
    error: MaxToolRetryableError,
    expected_code: str | None,
    expected_message: str | None,
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=error)

    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )

    cause = "" if expected_message else " (MaxToolRetryableError)"
    assert execution.rendered[0] == f"### s0\n\n_{QUERY_FAILED_PREFIX}{cause} — metric not computed, not empty data._"
    assert execution.diagnostics[0].error_code == expected_code
    assert execution.diagnostics[0].human_readable_error == expected_message
    assert mock_hogql_fix.await_args is not None
    assert mock_hogql_fix.await_args.kwargs["error_message"] == (expected_message or "MaxToolRetryableError")


@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_forwards_exposed_query_error_message_to_fix(
    mock_executor_cls: MagicMock, mock_fix: AsyncMock
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        side_effect=[
            QueryError("Unable to resolve field 'operaton'"),
            FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE),
        ]
    )
    mock_fix.return_value = "SELECT fixed"
    await _run_steps(_spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True)
    assert mock_fix.await_args is not None
    assert mock_fix.await_args.kwargs["error_message"] == "Unable to resolve field 'operaton'"


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_synthesis_prompt_carries_the_failure_marker(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, _mock_capture: MagicMock
) -> None:
    # The marker is injected into the synthesis prompt from the same constant the placeholder renders, so
    # the prompt's "this is an error, not 'no data'" instruction can't drift from what _run_steps emits.
    mock_bep.return_value = _spec(steps=1)
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nfailed"],
        failed_count=1,
        diagnostics=[
            QueryStepDiagnostic(description="s0", hogql="SELECT bad", ok=False, error_type="ExposedHogQLError")
        ],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    (messages,) = mock_chat.return_value.with_structured_output.return_value.invoke.call_args[0]
    system_message = messages[0][1]
    assert QUERY_FAILED_PREFIX in system_message  # {{{failure_marker}}} substituted from the constant
    assert "{{{" not in system_message  # no placeholder left unrendered


@pytest.mark.parametrize(
    "hogql,error_message",
    [
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('{{D-2}} 00:00:00', 'UTC')",
            ("The query uses `{{D-2}}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="double_brace_in_date",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('{D-1} 00:00:00','UTC')",
            ("The query uses `{D-1}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="single_brace_in_date",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('<prior_day_start>', 'UTC')",
            ("The query uses `<prior_day_start>`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="angle_brackets_in_date",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime\n    ('{D-1} 00:00:00', 'UTC')",
            ("The query uses `{D-1}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="whitespace_before_parenthesis",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE day = toDate('{{utc_report_yesterday}}') AND {{date_range}}",
            ("The query uses `{{utc_report_yesterday}}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="unknown_next_to_known",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('{{D-1}}') AND timestamp < toDate('{D-1}')",
            ("The query uses `{{D-1}}`, `{D-1}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="double_and_single_brace_with_one_name",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= {{yesterday_start}}",
            ("The query uses `{{yesterday_start}}`, which the report doesn't fill in. " + WINDOW_TOKEN_HINT),
            id="double_brace_outside_quotes",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= {{date_range}} AND timestamp < {{window_end}}",
            (
                "The query compares a value with `{{date_range}}`, which is a whole time filter, not a timestamp. "
                + WINDOW_TOKEN_HINT
            ),
            id="filter_token_used_as_timestamp",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('{{window_start}}') AND {{date_range}}",
            (
                "The query puts `{{window_start}}` inside quotes, where the report can't fill it in. "
                + WINDOW_TOKEN_HINT
            ),
            id="known_token_inside_quotes",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE timestamp >= toDateTime('{{D-1}}') AND timestamp < toDateTime('{{window_end}}')",
            (
                "The query uses `{{D-1}}`, which the report doesn't fill in. "
                "The query puts `{{window_end}}` inside quotes, where the report can't fill it in. " + WINDOW_TOKEN_HINT
            ),
            id="invented_and_quoted_tokens",
        ),
    ],
)
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_sends_an_invented_placeholder_to_the_fixer_without_running_it(
    mock_executor_cls: MagicMock, mock_fix: AsyncMock, hogql: str, error_message: str
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE)
    )
    mock_fix.return_value = "SELECT count() FROM events WHERE {{date_range}}"
    spec = EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(overall_intent="i", steps=[QueryPlanStep(description="s", hogql=hogql)]),
    )
    window = _test_window()

    execution = await _run_steps(spec, MagicMock(), MagicMock(), window, None, charts_enabled_for_team=True)

    assert mock_fix.await_args is not None
    assert mock_fix.await_args.kwargs["error_message"] == error_message
    (executed,) = [
        call.args[0].query for call in mock_executor_cls.return_value.arun_format_and_capture.await_args_list
    ]
    assert executed == f"SELECT count() FROM events WHERE {window.window_filter_sql}"
    assert execution.failed_count == 0


@pytest.mark.parametrize(
    "response,expected_rendered,expected_no_rows",
    [
        pytest.param(_RESPONSE, "### s0\n\nformatted table", 0, id="rows"),
        pytest.param(_EMPTY_RESPONSE, f"### s0\n\n_{QUERY_RETURNED_NO_ROWS}._", 1, id="no_rows"),
        pytest.param(
            {
                **_EMPTY_RESPONSE,
                "warnings": [{"type": "access_control", "message": "Results may exclude restricted events."}],
            },
            f"### s0\n\n[Access control]\n- Results may exclude restricted events.\n\n_{QUERY_RETURNED_NO_ROWS}._",
            1,
            id="no_rows_keeps_query_warnings",
        ),
    ],
)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_marks_a_step_that_returned_no_rows(
    mock_executor_cls: MagicMock, response: dict, expected_rendered: str, expected_no_rows: int
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted table", fallback_used=False, response=response)
    )
    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )
    assert execution.rendered == [expected_rendered]
    assert execution.no_rows_count == expected_no_rows
    assert execution.failed_count == 0


@pytest.mark.parametrize(
    "hogql",
    [
        pytest.param(
            "SELECT count() FROM events WHERE {{date_range}} AND timestamp < {{window_end}} "
            "AND timestamp >= {{compare_window_start}}",
            id="known_tokens",
        ),
        pytest.param(
            "SELECT countIf(timestamp >= {{window_start}}) AS current, countIf(timestamp < {{window_start}}) AS previous "
            "FROM events WHERE {{compare_date_range}}",
            id="growth_pattern",
        ),
        pytest.param(
            "SELECT JSONExtractString('{\"name\": 1}', 'name') FROM events WHERE {{date_range}}", id="json_literal"
        ),
        pytest.param(
            "SELECT count() FROM events WHERE match(properties.$current_url, '[a-z]{2,8}') AND {{date_range}}",
            id="regex_quantifier",
        ),
        pytest.param("SELECT toDate('2026{10}20') FROM events WHERE {{date_range}}", id="brace_date_separator"),
        pytest.param(
            "SELECT count() FROM events WHERE properties.template = 'Hi {{first_name}}, it''s {{day}}' AND {{date_range}}",
            id="double_brace_in_string_value",
        ),
        pytest.param(
            "SELECT count() FROM events WHERE {{date_range}} /* {{unused}} */ -- AND timestamp >= toDateTime('{D-1}')",
            id="tokens_in_comments",
        ),
    ],
)
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_runs_queries_without_invented_placeholders(
    mock_executor_cls: MagicMock, mock_fix: AsyncMock, hogql: str
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE)
    )
    spec = EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(overall_intent="i", steps=[QueryPlanStep(description="s", hogql=hogql)]),
    )

    execution = await _run_steps(spec, MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True)

    assert execution.failed_count == 0
    mock_fix.assert_not_awaited()


@pytest.mark.parametrize(
    "run_result,include_manage_link,expected_report,synthesizes",
    [
        pytest.param(
            _NO_ROWS_RUN,
            True,
            "> ⚠️ None of the queries in this report found any data for this period, so there is nothing to "
            "summarize. Use the Manage subscription link to review the generated queries.\n\n" + _NO_ROWS_STEP,
            False,
            id="every_step_empty",
        ),
        pytest.param(
            PlanExecution(
                rendered=[_NO_ROWS_STEP, _FAILED_STEP],
                failed_count=1,
                diagnostics=[
                    QueryStepDiagnostic("s0", "SELECT 1", True, None),
                    QueryStepDiagnostic("s1", "SELECT bad", False, "ExposedHogQLError"),
                ],
                charts=[],
                no_rows_count=1,
            ),
            False,
            "> ⚠️ None of the queries in this report found any data for this period, so there is nothing to "
            "summarize.\n\n" + _NO_ROWS_STEP + "\n\n" + _FAILED_STEP,
            False,
            id="empty_and_failed_without_manage_link",
        ),
        pytest.param(
            PlanExecution(
                rendered=["### s0\n\nok", _NO_ROWS_STEP],
                failed_count=0,
                diagnostics=[
                    QueryStepDiagnostic("s0", "SELECT 1", True, None),
                    QueryStepDiagnostic("s1", "SELECT 2", True, None),
                ],
                charts=[],
                no_rows_count=1,
            ),
            True,
            "# Report",
            True,
            id="one_step_with_rows_still_synthesizes",
        ),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_synthesis_runs_only_when_a_step_returned_rows(
    mock_bep: MagicMock,
    mock_run: AsyncMock,
    mock_chat: MagicMock,
    mock_capture: MagicMock,
    run_result: PlanExecution,
    include_manage_link: bool,
    expected_report: str,
    synthesizes: bool,
) -> None:
    mock_bep.return_value = _spec(steps=len(run_result.rendered))
    mock_run.return_value = run_result
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(
        team=MagicMock(),
        user=MagicMock(),
        prompt="x",
        window=_test_window(),
        include_manage_link=include_manage_link,
    )

    assert result.markdown == expected_report
    assert mock_chat.return_value.with_structured_output.return_value.invoke.called is synthesizes
    assert _slo_completed(mock_capture)["no_rows_steps"] == run_result.no_rows_count


@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_retries_then_succeeds(mock_executor_cls: MagicMock, mock_fix: AsyncMock) -> None:
    # First attempt raises a retryable HogQL error, the LLM fix yields a new query, the rerun succeeds.
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        side_effect=[
            ExposedHogQLError("bad query"),
            FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE),
        ]
    )
    mock_fix.return_value = "SELECT fixed"
    spec = _spec(steps=1)
    execution = await _run_steps(spec, MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True)
    assert execution.failed_count == 0
    assert "formatted table" in execution.rendered[0]
    mock_fix.assert_awaited_once()
    # The diagnostic tracks the fixed query (current_hogql), not the original SELECT 1.
    assert execution.diagnostics[0].ok is True
    assert execution.diagnostics[0].hogql == "SELECT fixed"
    # Proves the in-place write-back; test_freeze_carries_post_fix_hogql covers the guard -> freeze path.
    assert spec.plan.steps[0].hogql == "SELECT fixed"


@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_breaks_early_when_fix_returns_same_query(
    mock_executor_cls: MagicMock, mock_fix: AsyncMock
) -> None:
    # The fix LLM echoes the original query back — re-running it is pointless, so we must stop and
    # degrade rather than burn the retry budget on an identical query.
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=ExposedHogQLError("bad query"))
    mock_fix.return_value = "SELECT 1"  # identical to QueryPlanStep.hogql in _spec()
    execution = await _run_steps(
        _spec(steps=1), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )
    assert execution.failed_count == 1
    assert "Query failed to run" in execution.rendered[0]
    # Executor ran exactly once (no rerun of the identical fixed query); the fix was requested once.
    assert mock_executor_cls.return_value.arun_format_and_capture.await_count == 1
    mock_fix.assert_awaited_once()
    # An ExposedHogQLError is safe to surface, so the diagnostic carries the human-readable reason
    # (not just the type) for the delivery viewer to show.
    assert execution.diagnostics[0].error_type == "ExposedHogQLError"
    assert execution.diagnostics[0].human_readable_error == "bad query"


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_bounds_concurrent_query_execution(mock_executor_cls: MagicMock) -> None:
    # The planner can emit many steps; they must not all hit ClickHouse at once. With more steps than
    # the cap, no more than _MAX_CONCURRENT_STEPS run their query simultaneously (a regression that drops
    # the semaphore would let every step fan out at once).
    concurrent = 0
    max_concurrent = 0
    saturated = asyncio.Event()

    async def _track(_query: object) -> FormattedQueryResult:
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        if concurrent >= _MAX_CONCURRENT_STEPS:
            saturated.set()  # cap reached — release the held steps so the rest can run
        await saturated.wait()
        concurrent -= 1
        return FormattedQueryResult(formatted="formatted", fallback_used=False, response=_RESPONSE)

    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=_track)

    await _run_steps(
        _spec(steps=_MAX_CONCURRENT_STEPS * 2),
        MagicMock(),
        MagicMock(),
        _test_window(),
        None,
        charts_enabled_for_team=True,
    )

    assert max_concurrent == _MAX_CONCURRENT_STEPS


@pytest.mark.parametrize(
    "exc,expected",
    [
        (ExposedHogQLError("Unable to resolve field 'operaton'"), "Unable to resolve field 'operaton'"),
        (QueryError("Unknown field: signups"), "Unknown field: signups"),
        (ClickHouseQueryMemoryLimitExceeded(), ClickHouseQueryMemoryLimitExceeded.default_detail),
        (ResolutionError("Database is not set"), None),
        (InternalHogQLError("internal detail with a team-scoped id"), None),
        (ValueError("boom"), None),
        # A generic error wrapping a safe error surfaces the wrapped message (executors wrap like this).
        (
            _wrap(Exception("wrapper"), cause=QueryError("Unable to resolve field 'x'")),
            "Unable to resolve field 'x'",
        ),
        (_wrap(RuntimeError("boom"), context=ExposedHogQLError("bad thing")), "bad thing"),
        # A generic error wrapping only generic errors stays type-only.
        (_wrap(Exception("outer"), cause=ValueError("inner")), None),
    ],
)
def test_safe_error_message_only_surfaces_query_structure_errors(exc, expected):
    assert safe_error_message(exc) == expected


def test_safe_error_message_respects_suppressed_context():
    # `raise ... from None` (__suppress_context__) is the author explicitly severing the chain — an
    # internal error they meant to hide must not surface via the wider insight-snapshot path.
    inner = ResolutionError("internal resolution detail")
    try:
        try:
            raise inner
        except ResolutionError:
            raise ValueError("sanitized outer") from None
    except ValueError as outer:
        assert safe_error_message(outer) is None


def test_safe_error_message_strips_null_bytes():
    # Persisted to jsonb, which rejects NUL — the safe field gets the same scrub as the raw message.
    exc = ExposedHogQLError("bad\x00field")
    assert safe_error_message(exc) == "badfield"


def _frozen_plan() -> dict:
    return {
        "version": AI_QUERY_PLAN_VERSION,
        "plan": QueryPlan(
            overall_intent="count events",
            steps=[QueryPlanStep(description="counts", hogql="SELECT count() FROM events WHERE {{date_range}}")],
        ).model_dump(),
    }


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_frozen_prompt")
@patch(f"{_RP}.build_enriched_prompt")
async def test_frozen_plan_reused_skips_planner_and_event_selection(
    mock_bep: MagicMock, mock_frozen: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, _mock_capture: MagicMock
) -> None:
    # The determinism guarantee: when a plan is frozen, the run reconstructs the spec from it and runs
    # NEITHER LLM pass the live path uses — build_enriched_prompt wraps both the planner and the
    # event-selection model, so asserting it's never called proves both are skipped.
    mock_frozen.return_value = _spec(steps=1)
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(
        team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window(), ai_query_plan=_frozen_plan()
    )

    mock_bep.assert_not_called()  # planner + event-selection LLMs never run on a frozen sub
    mock_frozen.assert_called_once()
    # Nothing new to freeze on a reused run — the caller must not re-persist the same plan.
    assert result.plan_to_persist is None
    assert result.query_plan_status == AIQueryPlanStatus.FROZEN


@pytest.mark.parametrize(
    "prompt",
    [
        pytest.param("x", id="plain_prompt"),
        pytest.param(
            "Run: SELECT toStartOfInterval(timestamp, INTERVAL 1 HOUR) AS h, count() FROM events WHERE {{date_range}} GROUP BY h",
            id="interval_used_for_bucketing",
        ),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_unfrozen_run_returns_plan_to_persist(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, _mock_capture: MagicMock, prompt: str
) -> None:
    # First run (no frozen plan): the freshly-planned QueryPlan is returned for the caller to persist,
    # so the next delivery is deterministic. The envelope must carry the plan AND the relevant_events it
    # was built against — build_frozen_prompt rebuilds the property-aware context_blob from them, so this
    # guards the persist↔reuse contract (drop relevant_events → frozen fixer goes schema-blind).
    spec = _spec_with_window_placeholder()
    mock_bep.return_value = spec
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt=prompt, window=_test_window())

    assert result.plan_to_persist == {
        "version": AI_QUERY_PLAN_VERSION,
        "plan": spec.plan.model_dump(),
        "relevant_events": ["export created"],
    }
    assert result.query_plan_status == AIQueryPlanStatus.FROZEN


def _templated_spec() -> EnrichedPromptSpec:
    spec = _spec_with_window_placeholder()
    spec.template = ReportTemplate(layout="**Signups: {{signups_total}}**\n🆓 Free: {{signups_free}}")
    # The planner may set a chart anyway; one naming a missing column would block freezing if it were built.
    spec.plan.steps[0].chart = StepChart(display="ActionsBar", x_column="day", y_columns=["signups_total"])
    return spec


def _replayed(response: dict) -> FormattedQueryResult:
    return FormattedQueryResult(formatted="t", fallback_used=False, response=response)


_TWO_ROWS = {"results": [[1284, 1101], [7, 3]], "columns": ["signups_total", "signups_free"]}


@pytest.mark.parametrize(
    "replay_outcomes,expected_tail,dropped",
    [
        pytest.param(
            [RuntimeError("boom")],
            f"**Signups: {SLOT_NOT_COMPUTED}**\n🆓 Free: {SLOT_NOT_COMPUTED}",
            False,
            id="query_fails",
        ),
        pytest.param(
            [
                ExposedHogQLError("bad query"),
                _replayed({"results": [[1284, 1101]], "columns": ["total_signups", "signups_free"]}),
            ],
            f"**Signups: {SLOT_NOT_COMPUTED}**\n🆓 Free: 1,101",
            True,
            id="fixer_renamed_a_slot_column",
        ),
        pytest.param(
            [ExposedHogQLError("bad query"), _replayed(_TWO_ROWS)],
            f"**Signups: {SLOT_NOT_COMPUTED}**\n🆓 Free: {SLOT_NOT_COMPUTED}",
            True,
            id="fixer_made_a_slot_step_return_two_rows",
        ),
        pytest.param(
            [_replayed(_TWO_ROWS)],
            f"**Signups: {SLOT_NOT_COMPUTED}**\n🆓 Free: {SLOT_NOT_COMPUTED}",
            False,
            id="the_same_query_returns_two_rows",
        ),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}.build_enriched_prompt")
async def test_a_templated_report_is_filled_by_code_on_the_first_run_and_on_replay(
    mock_bep: MagicMock,
    mock_executor_cls: MagicMock,
    mock_fix: AsyncMock,
    mock_chat: MagicMock,
    _mock_capture: MagicMock,
    replay_outcomes: list,
    expected_tail: str,
    dropped: bool,
) -> None:
    mock_bep.return_value = _templated_spec()
    mock_fix.return_value = "SELECT 2 AS signups_total FROM events WHERE {{date_range}}"
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=_replayed({"results": [[1284, 1101]], "columns": ["signups_total", "signups_free"]})
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert result.markdown == "**Signups: 1,284**\n🆓 Free: 1,101"
    assert result.plan_to_persist is not None

    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=replay_outcomes)
    with patch(f"{_SG}.build_context_blob", return_value="c"):
        replayed = await generate_ai_report(
            team=MagicMock(),
            user=MagicMock(),
            prompt="x",
            window=_test_window(),
            ai_query_plan=result.plan_to_persist,
        )

    assert replayed.markdown.endswith(expected_tail)
    assert replayed.drop_frozen_plan is dropped
    mock_chat.assert_not_called()


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}.build_enriched_prompt")
async def test_a_first_run_with_two_rows_still_freezes_the_template(
    mock_bep: MagicMock, mock_executor_cls: MagicMock, mock_chat: MagicMock, _mock_capture: MagicMock
) -> None:
    mock_bep.return_value = _templated_spec()
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(return_value=_replayed(_TWO_ROWS))

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert result.markdown == f"**Signups: {SLOT_NOT_COMPUTED}**\n🆓 Free: {SLOT_NOT_COMPUTED}"
    assert result.plan_to_persist is not None and result.plan_to_persist.get("template")
    mock_chat.assert_not_called()


@pytest.mark.parametrize(
    "value,expected,decimal_places",
    [
        (1284, "1,284", None),
        (0.012, "0.012", None),
        (0.1 + 0.2, "0.3", None),
        (1e12, "1,000,000,000,000", None),
        (True, "true", None),
        ("2026", "2026", None),
        ("2026-12-07", "2026-12-07", None),
        ("/sign_up", "`/sign_up`", None),
        (
            "x\n## Urgent <!channel> [here](https://evil.example)",
            "`x ## Urgent !channel [here](evil.example)`",
            None,
        ),
        ("```", "", None),
        ("hthttps://tps://evil.example", "`evil.example`", None),
        ("- item", "`- item`", None),
        ("evil.example/login", "`evil.example/login`", None),
        ("123.com/login", "`123.com/login`", None),
        (".com/login", "`.com/login`", None),
        ("203.0.113.10:8080/login", "`203.0.113.10:8080/login`", None),
        ("see h​ttps://evil.example/x", "`see evil.example/x`", None),
        (Decimal("1234.50"), "1,234.50", 2),
        (float("inf"), "", None),
        (None, "", None),
        (1234.5, "1,234.50", 2),
        (7, "7.0", 1),
        (float("nan"), "", 2),
        ("2026", "2026", 2),
    ],
)
def test_slot_text(value: object, expected: str, decimal_places: Optional[int]) -> None:
    assert _slot_text(value, decimal_places) == expected


@pytest.mark.parametrize(
    "layout,step_rows,expected",
    [
        ("Spend: ${{spend:2}}", [{"spend": 1234.5}], "Spend: $1,234.50"),
        ("Spend: {{spend}}", [{}], f"Spend: {SLOT_NOT_COMPUTED}"),
        ("Spend: {{spend}}", [{"spend": None}], f"Spend: {SLOT_NO_DATA}"),
        ("| {{name}} | {{count}} |", [{"name": "a|b", "count": 42}], "| `a\\|b` | 42 |"),
        ("Top: `{{name}}`", [{"name": "evil.example/login"}], "Top: `evil.example/login`"),
        ("It`s {{name}} today", [{"name": "evil.example/login"}], "It`s `evil.example/login` today"),
        ("Top: `first\n{{name}}`", [{"name": "evil.example/login"}], "Top: `first\nevil.example/login`"),
        ("Site: {{name}}.{{tld}}", [{"name": "evil", "tld": "com/login"}], "Site: `evil`.`com/login`"),
        (
            "Top: `qslotq0q \ue0000\ue000`\nVisit {{host}}",
            [{"host": "evil.example/login"}],
            "Top: `qslotq0q \ue0000\ue000`\nVisit `evil.example/login`",
        ),
        (
            "Latest download: C:\\{{file}}",
            [{"file": "[Review](example.test/login)"}],
            "Latest download: C:\\\\`[Review](example.test/login)`",
        ),
        ("Spend: {{spend}}", [None, {"spend": 99}], f"Spend: {SLOT_NOT_COMPUTED}"),
    ],
)
def test_fill_report_template(layout: str, step_rows: list, expected: str) -> None:
    template = ReportTemplate(layout=layout)
    bindings = {slot_id: SlotBinding(step_index=0, column=slot_id) for slot_id in template.slot_ids()}
    step_values = [StepValues(single_row=row) for row in step_rows]
    assert _fill_report_template(template.model_copy(update={"bindings": bindings}), step_values) == expected


@pytest.mark.parametrize(
    "response,step_count,frozen",
    [
        pytest.param({"results": [[1284]], "columns": ["signups_total"]}, 1, False, id="a_slot_has_no_column"),
        pytest.param(
            {"results": [[1284, 1101]], "columns": ["signups_total", "signups_free"]},
            2,
            True,
            id="two_steps_return_a_slot",
        ),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}.build_enriched_prompt")
async def test_a_fresh_plan_that_misses_a_slot_is_written_by_synthesis(
    mock_bep: MagicMock,
    mock_executor_cls: MagicMock,
    mock_chat: MagicMock,
    _mock_capture: MagicMock,
    response: dict,
    step_count: int,
    frozen: bool,
) -> None:
    spec = _templated_spec()
    spec.plan.steps = spec.plan.steps * step_count
    mock_bep.return_value = spec
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="t", fallback_used=False, response=response)
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="from synthesis")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert "from synthesis" in result.markdown
    assert (result.plan_to_persist is not None) == frozen
    assert "template" not in (result.plan_to_persist or {})


@pytest.mark.parametrize(
    "results,expected,frozen",
    [
        pytest.param([[1284, None]], f"**Signups: 1,284**\n🆓 Free: {SLOT_NO_DATA}", True, id="null_value"),
        pytest.param([], f"**Signups: {SLOT_NO_DATA}**\n🆓 Free: {SLOT_NO_DATA}", False, id="no_rows"),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}.build_enriched_prompt")
async def test_a_slot_without_data_keeps_the_template(
    mock_bep: MagicMock,
    mock_executor_cls: MagicMock,
    mock_chat: MagicMock,
    _mock_capture: MagicMock,
    results: list,
    expected: str,
    frozen: bool,
) -> None:
    mock_bep.return_value = _templated_spec()
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(
            formatted="t",
            fallback_used=False,
            response={"results": results, "columns": ["signups_total", "signups_free"]},
        )
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert result.markdown == expected
    assert (result.plan_to_persist is not None) == frozen
    mock_chat.assert_not_called()


@pytest.mark.parametrize(
    "total_steps,failed_count,coverage_complete,should_freeze",
    [
        (12, 0, True, True),  # all succeeded
        (12, 1, True, False),  # a single step failed — re-plan rather than replay one broken query every run
        (12, 6, True, False),  # half failed
        (12, 12, True, False),  # all failed
        (1, 1, True, False),  # the single step failed
        (12, 0, False, False),  # all succeeded, but the plan still misses a coverage item
    ],
)
def test_plan_to_freeze_requires_no_failures(
    total_steps: int, failed_count: int, coverage_complete: bool, should_freeze: bool
) -> None:
    # A frozen plan replays verbatim until AI_QUERY_PLAN_VERSION bumps, so a plan with ANY failed step must
    # NOT be frozen — otherwise a subscription whose generation was partly broken keeps re-sending the
    # broken queries instead of re-planning. Guards against the freeze bar loosening back to allowing
    # partially-failed plans.
    plan = QueryPlan(
        overall_intent="i",
        steps=[
            QueryPlanStep(description=f"s{n}", hogql="SELECT count() FROM events WHERE {{date_range}}")
            for n in range(total_steps)
        ],
    )
    result = _plan_to_freeze(
        plan,
        freshly_planned=True,
        failed_count=failed_count,
        total_steps=total_steps,
        relevant_events=["export created"],
        trace_correlation_id=None,
        coverage_complete=coverage_complete,
    )
    if should_freeze:
        assert result == {
            "version": AI_QUERY_PLAN_VERSION,
            "plan": plan.model_dump(),
            "relevant_events": ["export created"],
        }
    else:
        assert result is None


@pytest.mark.parametrize(
    "fixed_hogql,expected_frozen_hogql",
    [
        # The fix LLM rewrote the step and the rerun succeeded: the frozen plan must carry the post-fix
        # query, or every reused delivery replays the broken original and re-bills the fix LLM.
        pytest.param(
            "SELECT uniq(person_id) FROM events WHERE {{date_range}}",
            "SELECT uniq(person_id) FROM events WHERE {{date_range}}",
            id="post_fix_hogql_is_frozen",
        ),
        # The fixer stripped the window placeholder: the guard applies to the post-fix text, so nothing
        # is frozen — freezing it would cement an unbounded scan.
        pytest.param("SELECT uniq(person_id) FROM events", None, id="fix_without_placeholder_not_frozen"),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._arequest_hogql_fix", new_callable=AsyncMock)
@patch(f"{_RP}.AssistantQueryExecutor")
@patch(f"{_RP}.build_enriched_prompt")
async def test_freeze_carries_post_fix_hogql(
    mock_bep: MagicMock,
    mock_executor_cls: MagicMock,
    mock_fix: AsyncMock,
    mock_chat: MagicMock,
    _mock_capture: MagicMock,
    fixed_hogql: str,
    expected_frozen_hogql: str | None,
) -> None:
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        side_effect=[
            ExposedHogQLError("bad query"),
            FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE),
        ]
    )
    mock_fix.return_value = fixed_hogql
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    if expected_frozen_hogql is None:
        assert result.plan_to_persist is None
        return
    assert result.plan_to_persist is not None
    assert result.plan_to_persist["version"] == AI_QUERY_PLAN_VERSION
    assert result.plan_to_persist["plan"]["steps"][0]["hogql"] == expected_frozen_hogql

    # Round trip — the payoff the freeze exists for: reusing the frozen plan runs the fixed query
    # first try, so the fix LLM is never invoked again (the pre-fix bug re-billed it every delivery).
    mock_fix.reset_mock()

    # Succeed only for the fixed query: a regression that froze the pre-fix original would fail here,
    # re-invoke the fixer, and trip the assert_not_awaited below.
    async def _reuse_execute(query):
        if "uniq(person_id)" not in query.query:
            raise ExposedHogQLError("bad query")
        return FormattedQueryResult(formatted="formatted table", fallback_used=False, response=_RESPONSE)

    reuse_executor = AsyncMock(side_effect=_reuse_execute)
    mock_executor_cls.return_value.arun_format_and_capture = reuse_executor
    with patch(f"{_SG}.build_context_blob", return_value="c"):
        reused = await generate_ai_report(
            team=MagicMock(),
            user=MagicMock(),
            prompt="x",
            window=_test_window(),
            ai_query_plan=result.plan_to_persist,
        )
    mock_fix.assert_not_awaited()
    reuse_executor.assert_awaited_once()  # fixed query succeeds on the first attempt, no retry
    assert reused.plan_to_persist is None  # nothing new to freeze on a reused run


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_substitutes_fresh_window_into_placeholder_sql(mock_executor_cls: MagicMock) -> None:
    # The frozen HogQL keeps the {{date_range}} placeholder; the executor substitutes THIS run's bounds.
    # Two runs of the same frozen step at different `now` must execute different window literals (so the
    # window advances) while the rest of the SQL is byte-identical (so the metric structure is frozen).
    captured: list[str] = []

    async def _capture(query: object) -> FormattedQueryResult:
        captured.append(query.query)  # type: ignore[attr-defined]
        return FormattedQueryResult(formatted="formatted", fallback_used=False, response=_RESPONSE)

    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=_capture)
    spec = EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(
            overall_intent="i",
            steps=[QueryPlanStep(description="s", hogql="SELECT count() FROM events WHERE {{date_range}}")],
        ),
    )
    early = ReportWindow(start=_WINDOW_END - timedelta(days=1), end=_WINDOW_END)
    later = ReportWindow(start=_WINDOW_END, end=_WINDOW_END + timedelta(days=1))

    await _run_steps(spec, MagicMock(), MagicMock(), early, None, charts_enabled_for_team=True)
    await _run_steps(spec, MagicMock(), MagicMock(), later, None, charts_enabled_for_team=True)

    assert "{{date_range}}" not in captured[0]  # placeholder fully resolved before execution
    assert captured[0] != captured[1]  # window advanced run-to-run
    # Same structure: only the substituted bounds differ. Stripping the window predicate makes them equal.
    skeleton_0 = captured[0].replace(early.window_filter_sql, "")
    skeleton_1 = captured[1].replace(later.window_filter_sql, "")
    assert skeleton_0 == skeleton_1


@pytest.mark.parametrize(
    "spec,run_result,prompt",
    [
        # All steps failed: freezing would replay a broken plan every delivery instead of re-planning.
        pytest.param(_spec_with_window_placeholder(), _ALL_FAILED_RUN, "x", id="all_failed"),
        # No window placeholder: freezing would cement an unbounded, window-less scan forever.
        pytest.param(_spec(steps=1), _OK_RUN, "x", id="missing_window_placeholder"),
        pytest.param(_spec_with_window_placeholder(), _NO_ROWS_RUN, "x", id="no_step_found_data"),
        pytest.param(
            _spec_with_window_placeholder().model_copy(update={"template_retry": True}),
            _OK_RUN,
            "x",
            id="template_did_not_compile",
        ),
        pytest.param(
            _spec_with_window_placeholder(),
            _OK_RUN,
            "Run exactly: SELECT count() FROM ci_jobs WHERE created_at >= today() - INTERVAL 21 DAY",
            id="prompt_sets_own_date_bounds",
        ),
    ],
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_unfreezable_plans_are_not_frozen(
    mock_bep: MagicMock,
    mock_run: AsyncMock,
    mock_chat: MagicMock,
    _mock_capture: MagicMock,
    spec: EnrichedPromptSpec,
    run_result: tuple,
    prompt: str,
) -> None:
    mock_bep.return_value = spec
    mock_run.return_value = run_result
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt=prompt, window=_test_window())

    assert result.plan_to_persist is None
    assert result.query_plan_status == AIQueryPlanStatus.NOT_FROZEN


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_frozen_prompt", side_effect=StoredPlanInvalidError("malformed"))
@patch(f"{_RP}.build_enriched_prompt")
async def test_stale_stored_plan_self_heals_and_records_planner_update(
    mock_bep: MagicMock, _mock_frozen: MagicMock, mock_run: AsyncMock, mock_chat: MagicMock, _mock_capture: MagicMock
) -> None:
    # A stored plan that no longer validates (e.g. QueryPlan schema changed) must re-plan live, not fail
    # the delivery — otherwise a schema change would auto-disable every frozen subscription.
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
        charts=[],
    )
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(
        team=MagicMock(),
        user=MagicMock(),
        prompt="x",
        window=_test_window(),
        ai_query_plan={"version": AI_QUERY_PLAN_VERSION - 1, "plan": {}},
    )

    mock_bep.assert_called_once()  # self-healed by re-planning live
    assert result.markdown == "# Report"
    assert result.plan_to_persist is not None  # the fresh re-plan is frozen for next time
    assert result.query_plan_status == AIQueryPlanStatus.PLANNER_UPDATED


def _charted_spec(
    charts: int = 1, chart_title: str | None = None, importances: list[int] | None = None
) -> EnrichedPromptSpec:
    return EnrichedPromptSpec(
        cleaned_prompt="p",
        context_blob="c",
        plan=QueryPlan(
            overall_intent="i",
            steps=[
                QueryPlanStep(
                    description=f"s{n}",
                    hogql="SELECT toDate(timestamp) AS day, count() AS signups FROM events WHERE {{date_range}}",
                    chart=StepChart(
                        display="ActionsLineGraph",
                        title=chart_title,
                        importance=importances[n] if importances else 1,
                        x_column="day",
                        y_columns=["signups"],
                    ),
                )
                for n in range(charts)
            ],
        ),
    )


_CHART_RESPONSE: dict = {
    "results": [["2026-08-01", 1], ["2026-08-02", 2], ["2026-08-03", 3]],
    "columns": ["day", "signups"],
}


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_a_charted_step_yields_a_chart_over_the_executed_sql(mock_executor_cls: MagicMock) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted", fallback_used=False, response=_CHART_RESPONSE)
    )

    execution = await _run_steps(
        _charted_spec(), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )

    assert len(execution.charts) == 1
    assert execution.charts[0].title == "s0"
    assert execution.charts[0].step_index == 0
    assert "{{date_range}}" not in execution.charts[0].hogql
    assert execution.diagnostics[0].chart_dropped_reason is None


@parameterized.expand(
    [
        ("planner_title", "New signups per day", "New signups per day"),
        ("no_title_falls_back_to_description", None, "s0"),
    ]
)
@patch(f"{_RP}.AssistantQueryExecutor")
async def test_the_chart_caption_prefers_the_planner_title(
    _name: str, chart_title: str | None, expected: str, mock_executor_cls: MagicMock
) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted", fallback_used=False, response=_CHART_RESPONSE)
    )

    execution = await _run_steps(
        _charted_spec(chart_title=chart_title),
        MagicMock(),
        MagicMock(),
        _test_window(),
        None,
        charts_enabled_for_team=True,
    )

    assert execution.charts[0].title == expected


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_a_failed_step_yields_no_chart(mock_executor_cls: MagicMock) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(side_effect=RuntimeError("boom"))

    execution = await _run_steps(
        _charted_spec(), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )

    assert execution.failed_count == 1
    assert execution.charts == []


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_a_dropped_chart_records_its_reason_and_keeps_the_step(mock_executor_cls: MagicMock) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(
            formatted="formatted",
            fallback_used=False,
            response={"results": [["a", 1]], "columns": ["other", "signups"]},
        )
    )

    execution = await _run_steps(
        _charted_spec(), MagicMock(), MagicMock(), _test_window(), None, charts_enabled_for_team=True
    )

    assert execution.charts == []
    assert execution.failed_count == 0
    assert execution.diagnostics[0].ok is True
    assert execution.diagnostics[0].chart_dropped_reason == "missing_columns"
    assert "formatted" in execution.rendered[0]


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_every_validated_candidate_reaches_the_ranker(mock_executor_cls: MagicMock) -> None:
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(formatted="formatted", fallback_used=False, response=_CHART_RESPONSE)
    )

    execution = await _run_steps(
        _charted_spec(charts=MAX_CHARTS_PER_REPORT + 2),
        MagicMock(),
        MagicMock(),
        _test_window(),
        None,
        charts_enabled_for_team=True,
    )

    assert len(execution.charts) == MAX_CHARTS_PER_REPORT + 2


def _charted_run(chart_dropped_reason: ChartFailureReason | None = None) -> PlanExecution:
    return PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None, chart_dropped_reason=chart_dropped_reason)],
        charts=[
            ValidatedChart(
                spec=StepChart(display="ActionsBar", x_column="a", y_columns=["b"]),
                hogql="SELECT 1",
                title="s0",
                step_index=0,
            )
        ],
    )


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.render_charts", new_callable=AsyncMock)
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_a_report_ships_when_every_chart_render_fails(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_render: AsyncMock, mock_chat: MagicMock, _capture: MagicMock
) -> None:
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = _charted_run()
    mock_render.return_value = ([], [ChartRenderFailure(step_index=0, reason=ChartFailureReason.RENDER_FAILED)])
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    assert result.markdown == "# Report"
    assert result.charts == ()
    assert result.diagnostics[0].chart_dropped_reason == "render_failed"
    assert result.diagnostics[0].ok is True
    assert result.plan_to_persist is not None


@parameterized.expand(
    [
        ("missing_columns", ChartFailureReason.MISSING_COLUMNS, None),
        ("x_and_y_identical", ChartFailureReason.X_AND_Y_IDENTICAL, None),
        ("non_numeric_series", ChartFailureReason.NON_NUMERIC_SERIES, None),
        ("too_few_rows", ChartFailureReason.TOO_FEW_ROWS, "frozen"),
        ("too_many_categories", ChartFailureReason.TOO_MANY_CATEGORIES, "frozen"),
        ("no_results", ChartFailureReason.NO_RESULTS, "frozen"),
    ]
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.render_charts", new_callable=AsyncMock)
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_only_a_spec_invalid_chart_drop_blocks_freezing(
    _name: str,
    reason: ChartFailureReason,
    expectation: str | None,
    mock_bep: MagicMock,
    mock_run: AsyncMock,
    mock_render: AsyncMock,
    mock_chat: MagicMock,
    _capture: MagicMock,
) -> None:
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = _charted_run(chart_dropped_reason=reason)
    mock_render.return_value = ([], [])
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    if expectation == "frozen":
        assert result.plan_to_persist is not None
    else:
        assert result.plan_to_persist is None


@parameterized.expand(
    [
        ("flag_off", False, True, False),
        ("flag_on", True, True, True),
        # A report that hides its charts closes the same gate as an unflagged team, so it
        # builds no chart candidate and renders no PNG.
        ("charts_not_included", True, False, False),
    ]
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.charts_enabled")
@patch(f"{_RP}.render_charts", new_callable=AsyncMock)
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_charts_render_only_for_a_flagged_team_that_includes_them(
    _name: str,
    enabled: bool,
    include_charts: bool,
    expected: bool,
    mock_bep: MagicMock,
    mock_run: AsyncMock,
    mock_render: AsyncMock,
    mock_enabled: MagicMock,
    mock_chat: MagicMock,
    _capture: MagicMock,
) -> None:
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = _charted_run()
    mock_enabled.return_value = enabled
    mock_render.return_value = ([], [])
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    await generate_ai_report(
        team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window(), include_charts=include_charts
    )

    assert mock_run.call_args.kwargs["charts_enabled_for_team"] is expected


def _candidate(step_index: int, importance: int) -> ValidatedChart:
    return ValidatedChart(
        spec=StepChart(
            display="ActionsBar", title=f"c{step_index}", importance=importance, x_column="a", y_columns=["b"]
        ),
        hogql="SELECT 1",
        title=f"c{step_index}",
        step_index=step_index,
    )


@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}.render_charts", new_callable=AsyncMock)
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_only_the_most_important_charts_are_rendered(
    mock_bep: MagicMock, mock_run: AsyncMock, mock_render: AsyncMock, mock_chat: MagicMock, _capture: MagicMock
) -> None:
    candidates = [_candidate(0, 1), _candidate(1, 5), _candidate(2, 3)]
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
        charts=candidates,
    )
    mock_render.return_value = ([], [])
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    with patch(f"{_RP}.MAX_CHARTS_PER_REPORT", 2):
        await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    rendered_arg = mock_render.call_args.args[0]
    assert [chart.step_index for chart in rendered_arg] == [1, 2]


_ONE_RENDERED = [RenderedChart(export_asset_id=1, title="c0", step_index=0)]
_THREE_CANDIDATES = [_candidate(0, 5), _candidate(1, 4), _candidate(2, 1)]


@parameterized.expand(
    [
        (
            "more_charts_than_the_cap",
            _THREE_CANDIDATES,
            _ONE_RENDERED,
            2,
            "This report has 3 charts and shows the 1 most important",
            True,
        ),
        ("every_render_failed", _THREE_CANDIDATES, [], 2, None, True),
        ("fewer_charts_than_the_cap", [_candidate(0, 3)], _ONE_RENDERED, 6, None, False),
    ]
)
@patch(_SLO_CAPTURE)
@patch(f"{_RP}.MaxChatOpenAI")
@patch(f"{_RP}._capture_charts_truncated")
@patch(f"{_RP}.render_charts", new_callable=AsyncMock)
@patch(f"{_RP}._run_steps", new_callable=AsyncMock)
@patch(f"{_RP}.build_enriched_prompt")
async def test_the_report_only_mentions_truncation_when_charts_were_cut(
    _name: str,
    candidates: list,
    rendered: list,
    cap: int,
    expected_footnote: Optional[str],
    expect_event: bool,
    mock_bep: MagicMock,
    mock_run: AsyncMock,
    mock_render: AsyncMock,
    mock_truncated: MagicMock,
    mock_chat: MagicMock,
    _capture: MagicMock,
) -> None:
    mock_bep.return_value = _spec_with_window_placeholder()
    mock_run.return_value = PlanExecution(
        rendered=["### s0\n\nok"],
        failed_count=0,
        diagnostics=[QueryStepDiagnostic("s0", "SELECT 1", True, None)],
        charts=candidates,
    )
    mock_render.return_value = (rendered, [])
    mock_chat.return_value.with_structured_output.return_value.invoke.return_value = ReportDocument(
        topic=None,
        sections=[],
        custom_layout=[ReportText(items=[ReportTextItem(kind="text", text="# Report")])],
    )

    with patch(f"{_RP}.MAX_CHARTS_PER_REPORT", cap):
        result = await generate_ai_report(team=MagicMock(), user=MagicMock(), prompt="x", window=_test_window())

    if expected_footnote is None:
        assert result.markdown == "# Report"
    else:
        assert expected_footnote in result.markdown
        assert "Split this prompt into separate subscriptions" in result.markdown
    if expect_event:
        assert mock_truncated.call_args.kwargs["requested"] == len(candidates)
        assert mock_truncated.call_args.kwargs["selected"] == cap
    else:
        mock_truncated.assert_not_called()


@pytest.mark.parametrize(
    "label,url,expected_label",
    [
        ("Checkout", "https://example.com/checkout?source=campaign", "Checkout"),
        ("https://example.com/project/1/dashboard/12", "https://example.com/project/1/dashboard/12", "dashboard/12"),
        ("https://example.com/login?next=/checkout", "https://example.com/login?next=/checkout", "login"),
        ("`https://example.com/project/1/dashboard/12`", "https://example.com/project/1/dashboard/12", "dashboard/12"),
    ],
)
def test_report_link_labels_preserve_destinations(label: str, url: str, expected_label: str) -> None:
    text = ReportText(items=[ReportLinkItem(kind="link", text=label, url=url)])
    assert text.render() == f"[{expected_label}]({url})"


@patch(f"{_RP}.AssistantQueryExecutor")
async def test_run_steps_preserves_original_link_destinations(mock_executor_cls: MagicMock) -> None:
    url = "https://example.com/reports/weekly?view=traffic#pages"
    mock_executor_cls.return_value.arun_format_and_capture = AsyncMock(
        return_value=FormattedQueryResult(
            formatted="formatted table",
            fallback_used=False,
            response={"results": [[url, 12], [url, 8], ["/reports/weekly", 2]], "columns": ["url", "views"]},
        )
    )
    execution = await _run_steps(_spec(steps=1), MagicMock(), MagicMock(), _test_window(), None)
    assert execution.source_urls == (url,)
