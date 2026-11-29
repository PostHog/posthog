import json
from collections.abc import Generator, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from unittest.mock import MagicMock, patch

import requests
from botocore.credentials import Credentials

from products.warehouse_sources.sources.aws_waf._config import AwsWafSourceConfig
from products.warehouse_sources.sources.aws_waf.aws_waf import (
    AwsWafClient,
    AwsWafError,
    AwsWafResumeConfig,
    AwsWafRetryableError,
    aws_waf_source,
    error_for_response,
    validate_credentials,
)
from products.warehouse_sources.sources.aws_waf.source import AwsWafSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

CREDENTIALS = Credentials("AKIAEXAMPLE", "example-secret", "example-token")

MODULE = "products.warehouse_sources.sources.aws_waf.aws_waf"


def config(**overrides: Any) -> AwsWafSourceConfig:
    return AwsWafSourceConfig.from_dict(
        {
            "aws_access_key_id": "AKIAEXAMPLE",
            "aws_secret_access_key": "example-secret",
            "aws_session_token": "example-token",
            "aws_region": "eu-west-1",
            "scope": "REGIONAL",
            **overrides,
        }
    )


def response(body: object, status: int = 200, headers: dict[str, str] | None = None) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    result.headers.update(headers or {})
    return result


@pytest.fixture
def session() -> Iterator[MagicMock]:
    with patch(f"{MODULE}.make_tracked_session") as factory:
        factory.return_value.post.return_value = response({"WebACLs": []})
        yield factory.return_value


def manager(state: AwsWafResumeConfig | None = None) -> MagicMock:
    result = MagicMock(spec=ResumableSourceManager)
    result.load_state.return_value = state
    return result


def driver() -> SourceDriver:
    return SourceDriver(AwsWafSource(), config())


@pytest.mark.parametrize(
    "scope,region,host,signing_region",
    [
        ("REGIONAL", "eu-west-1", "wafv2.eu-west-1.amazonaws.com", "eu-west-1"),
        ("CLOUDFRONT", "eu-west-1", "wafv2.us-east-1.amazonaws.com", "us-east-1"),
        ("REGIONAL", "cn-north-1", "wafv2.cn-north-1.amazonaws.com.cn", "cn-north-1"),
        ("REGIONAL", "us-gov-west-1", "wafv2.us-gov-west-1.amazonaws.com", "us-gov-west-1"),
    ],
)
@pytest.mark.parametrize("token", [None, "example-token"])
def test_signed_requests(
    session: MagicMock, scope: str, region: str, host: str, signing_region: str, token: str | None
) -> None:
    credentials = Credentials("AKIAEXAMPLE", "example-secret", token)
    assert validate_credentials(config(scope=scope, aws_region=region), credentials) == (
        True,
        None,
    )
    args, kwargs = session.post.call_args
    assert args == (f"https://{host}/",)
    assert json.loads(kwargs["data"]) == {"Scope": scope, "Limit": 1}
    headers = kwargs["headers"]
    assert headers["X-Amz-Target"] == "AWSWAF_20190729.ListWebACLs"
    assert headers["Content-Type"] == "application/x-amz-json-1.1"
    assert f"/{signing_region}/wafv2/aws4_request" in headers["Authorization"]
    assert "x-amz-target" in headers["Authorization"]
    assert headers["X-Amz-Date"]
    assert headers.get("X-Amz-Security-Token") == token
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == 60
    session.close.assert_called_once()


@pytest.mark.parametrize(
    "table,list_operation,list_key,get_operation,object_key,detail",
    [
        (
            "web_acls",
            "ListWebACLs",
            "WebACLs",
            "GetWebACL",
            "WebACL",
            {"Rules": [{"Name": "rule"}], "DefaultAction": {"Block": {}}},
        ),
        ("rule_groups", "ListRuleGroups", "RuleGroups", "GetRuleGroup", "RuleGroup", {"Capacity": 10, "Rules": []}),
        (
            "ip_sets",
            "ListIPSets",
            "IPSets",
            "GetIPSet",
            "IPSet",
            {"IPAddressVersion": "IPV4", "Addresses": ["192.0.2.0/24"]},
        ),
        (
            "regex_pattern_sets",
            "ListRegexPatternSets",
            "RegexPatternSets",
            "GetRegexPatternSet",
            "RegexPatternSet",
            {"RegularExpressionList": [{"RegexString": "example"}]},
        ),
    ],
)
def test_full_refresh_pagination_and_details(
    session: MagicMock,
    table: str,
    list_operation: str,
    list_key: str,
    get_operation: str,
    object_key: str,
    detail: dict[str, Any],
) -> None:
    summary = {"Id": "00000000-0000-0000-0000-000000000001", "Name": "example"}
    resource = {**summary, "ARN": f"arn:aws:wafv2:eu-west-1:123456789012:regional/{table}/example/id", **detail}
    session.post.side_effect = [
        response({list_key: [], "NextMarker": "page-2"}),
        response({list_key: [summary], "NextMarker": "page-3"}),
        response({object_key: resource, "LockToken": "unused"}),
        response({list_key: [{**summary, "Name": "terminal"}]}),
        response({object_key: {**resource, "ARN": resource["ARN"] + "2", "Name": "terminal"}}),
    ]
    resume = manager()
    stream = aws_waf_source(config(), CREDENTIALS, table, resume)
    batches = list(cast(Iterable[list[dict[str, Any]]], stream.items()))
    assert [row["name"] for batch in batches for row in batch] == ["example", "terminal"]
    row = batches[0][0]
    assert row["arn"] == resource["ARN"]
    assert row["region"] == "eu-west-1"
    assert row["scope"] == "REGIONAL"
    assert "lock_token" not in row
    if table == "web_acls":
        assert row["default_action"] == {"Block": {}}
        assert row["rules"] == [{"Name": "rule"}]
    elif table == "ip_sets":
        assert row["ip_address_version"] == "IPV4"
        assert row["addresses"] == ["192.0.2.0/24"]
    elif table == "regex_pattern_sets":
        assert row["regular_expression_list"] == [{"RegexString": "example"}]
    else:
        assert row["capacity"] == 10
    requests_sent = [call.kwargs for call in session.post.call_args_list]
    assert [request["headers"]["X-Amz-Target"] for request in requests_sent] == [
        f"AWSWAF_20190729.{operation}"
        for operation in [list_operation, list_operation, get_operation, list_operation, get_operation]
    ]
    assert [json.loads(request["data"]) for request in requests_sent] == [
        {"Scope": "REGIONAL", "Limit": 100},
        {"Scope": "REGIONAL", "Limit": 100, "NextMarker": "page-2"},
        {"Scope": "REGIONAL", **summary},
        {"Scope": "REGIONAL", "Limit": 100, "NextMarker": "page-3"},
        {"Scope": "REGIONAL", **summary, "Name": "terminal"},
    ]
    assert [call.args[0] for call in resume.save_state.call_args_list] == [
        AwsWafResumeConfig(next_marker="page-2"),
        AwsWafResumeConfig(next_marker="page-3"),
        AwsWafResumeConfig(),
    ]
    assert resume.safe_point.call_count == 3
    resume.clear_state.assert_not_called()
    assert stream.on_complete is not None
    stream.on_complete()
    resume.clear_state.assert_called_once()


@pytest.mark.parametrize("marker", ["saved-page", None])
def test_resume_from_checkpoint(marker: str | None) -> None:
    result = driver().run(
        "web_acls",
        [ScriptedResponse(json={"WebACLs": []})],
        resume_state=AwsWafResumeConfig(next_marker=marker),
    )
    assert result.raised is None
    assert result.items == []
    payload = result.requests[0].json()
    if marker:
        assert payload["NextMarker"] == marker
    else:
        assert "NextMarker" not in payload
    assert result.saved_states == [AwsWafResumeConfig()]
    assert result.committed_states == [AwsWafResumeConfig()]


def test_checkpoint_is_staged_before_yield(session: MagicMock) -> None:
    session.post.side_effect = [
        response({"WebACLs": [{"Name": "example", "Id": "id"}], "NextMarker": "next"}),
        response({"WebACL": {"ARN": "arn:example", "Name": "example", "Id": "id"}}),
    ]
    resume = manager()
    rows = cast(Generator[list[dict[str, Any]]], aws_waf_source(config(), CREDENTIALS, "web_acls", resume).items())
    assert next(rows)[0]["arn"] == "arn:example"
    resume.save_state.assert_called_once_with(AwsWafResumeConfig(next_marker="next"))
    rows.close()
    resume.clear_state.assert_not_called()
    session.close.assert_called_once()


@pytest.mark.parametrize("error_code", ["WAFNonexistentItemException", "AccessDeniedException"])
def test_resource_deleted_or_denied_during_sync(session: MagicMock, error_code: str) -> None:
    session.post.side_effect = [
        response({"IPSets": [{"Name": "example", "Id": "id"}]}),
        response({"__type": error_code}, 400),
    ]
    resume = manager()
    stream = aws_waf_source(config(), CREDENTIALS, "ip_sets", resume)
    if error_code == "WAFNonexistentItemException":
        assert list(cast(Iterable[Any], stream.items())) == []
        resume.save_state.assert_called_once_with(AwsWafResumeConfig())
        resume.safe_point.assert_called_once()
    else:
        with pytest.raises(AwsWafError, match=error_code):
            list(cast(Iterable[Any], stream.items()))
        resume.save_state.assert_not_called()
    session.close.assert_called_once()


def test_repeated_marker_fails_without_advancing_checkpoint() -> None:
    saved = AwsWafResumeConfig(next_marker="saved")
    result = driver().run(
        "web_acls",
        [ScriptedResponse(json={"WebACLs": [], "NextMarker": "saved"})],
        resume_state=saved,
    )
    assert isinstance(result.raised, ValueError)
    assert "repeated pagination marker" in str(result.raised)
    assert result.saved_states == []
    assert result.final_state == saved


@pytest.mark.parametrize(
    "schema,scope,expected_reason",
    [
        (None, "REGIONAL", None),
        ("ip_sets", "REGIONAL", "Grant wafv2:ListIPSets and wafv2:GetIPSet for this table."),
        (
            "sampled_requests",
            "REGIONAL",
            "Grant wafv2:ListWebACLs, wafv2:GetWebACL and wafv2:GetSampledRequests for this table.",
        ),
        ("request_metrics", "REGIONAL", "Grant cloudwatch:ListMetrics and cloudwatch:GetMetricData for this table."),
        ("settlement_records", "CLOUDFRONT", "Grant wafv2:ListSettlementRecords for this table."),
        ("revenue_statistics", "CLOUDFRONT", "Grant wafv2:GetRevenueStatisticsTimeSeries for this table."),
    ],
)
@pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException", "WAFUnauthorizedOperationException"])
def test_missing_permissions_at_creation_or_schema_probe(
    schema: str | None, scope: str, expected_reason: str | None, code: str
) -> None:
    with scripted_network([ScriptedResponse(status=400, json={"__type": f"com.amazonaws.wafv2#{code}"})]) as network:
        valid, reason = validate_credentials(config(scope=scope), CREDENTIALS, schema)
    assert valid is (schema is None)
    assert reason == expected_reason
    assert len(network.requests_log) == 1


def test_schema_probe_checks_detail_permission() -> None:
    with scripted_network(
        [
            ScriptedResponse(json={"IPSets": [{"Id": "id", "Name": "example"}]}),
            ScriptedResponse(status=400, json={"__type": "AccessDeniedException"}),
        ]
    ) as network:
        valid, reason = validate_credentials(config(), CREDENTIALS, "ip_sets")
    assert not valid
    assert reason and "wafv2:GetIPSet" in reason
    assert network.requests_log[-1].json() == {"Scope": "REGIONAL", "Id": "id", "Name": "example"}


@pytest.mark.parametrize(
    "code,expected",
    [
        ("UnrecognizedClientException", "access key"),
        ("InvalidClientTokenId", "access key"),
        ("InvalidSignatureException", "signature"),
        ("SignatureDoesNotMatch", "signature"),
        ("ExpiredTokenException", "expired"),
        ("ExpiredToken", "expired"),
        ("OptInRequired", "Enable AWS WAF"),
        ("SubscriptionRequiredException", "subscription"),
    ],
)
def test_credential_errors_are_actionable_and_non_retryable(code: str, expected: str) -> None:
    error_response = response({"__type": code, "Message": "AWS rejected this request."}, 400)
    with scripted_network(
        [ScriptedResponse(status=400, json={"__type": code, "Message": "AWS rejected this request."})]
    ) as network:
        valid, reason = validate_credentials(config(), CREDENTIALS)
    assert not valid and reason and expected in reason
    error = error_for_response(error_response)
    mapped = [
        message for pattern, message in AwsWafSource().get_non_retryable_errors().items() if pattern in str(error)
    ]
    assert mapped and all(message and expected in message for message in mapped)
    assert len(network.requests_log) == 1


@pytest.mark.parametrize(
    "status,body,headers,code,retryable",
    [
        (400, {"__type": "aws#ThrottlingException"}, {}, "ThrottlingException", True),
        (429, {}, {"Retry-After": "3"}, "HTTP 429", True),
        (500, {"__type": "WAFInternalErrorException"}, {}, "WAFInternalErrorException", True),
        (503, "unavailable", {}, "HTTP 503", True),
        (400, {"__type": "WAFInvalidParameterException"}, {}, "WAFInvalidParameterException", False),
        (403, {}, {"x-amzn-ErrorType": "AccessDeniedException:http"}, "AccessDeniedException", False),
        (302, {}, {}, "HTTP 302", False),
    ],
)
def test_error_classification(status: int, body: object, headers: dict[str, str], code: str, retryable: bool) -> None:
    error = error_for_response(response(body, status, headers))
    assert error.code == code
    assert isinstance(error, AwsWafRetryableError) is retryable
    if status == 429:
        assert isinstance(error, AwsWafRetryableError) and error.retry_after == 3


@pytest.mark.parametrize("status,code", [(400, "ThrottlingException"), (429, "TooManyRequests"), (503, "Unavailable")])
def test_transient_errors_retry_without_transport_retry(status: int, code: str) -> None:
    with scripted_network(
        [ScriptedResponse(status=status, json={"__type": code}), ScriptedResponse(json={"WebACLs": []})]
    ) as network:
        client = AwsWafClient(config(), CREDENTIALS)
        assert client.request("ListWebACLs", {"Scope": "REGIONAL", "Limit": 1}) == {"WebACLs": []}
        client.close()
    assert len(network.requests_log) == 2


def test_retries_stop_after_five_attempts() -> None:
    with scripted_network(always(ScriptedResponse(status=400, json={"__type": "ThrottlingException"}))) as network:
        client = AwsWafClient(config(), CREDENTIALS)
        with pytest.raises(AwsWafRetryableError, match="ThrottlingException"):
            client.request("ListWebACLs", {"Scope": "REGIONAL", "Limit": 1})
        client.close()
    assert len(network.requests_log) == 5


@pytest.mark.parametrize("schema,capture", [(None, True), ("sampled_requests", False)])
def test_tracked_transport_redacts_secrets_and_disables_nested_retries(schema: str | None, capture: bool) -> None:
    with scripted_network([ScriptedResponse(json={"WebACLs": []})]) as network:
        assert validate_credentials(config(), CREDENTIALS, schema) == (True, None)
    assert network.session_options[0]["retry"].total == 0
    assert set(network.session_options[0]["redact_values"]) == {"AKIAEXAMPLE", "example-secret", "example-token"}
    assert network.session_options[0]["capture"] is capture


def test_service_errors_do_not_become_credential_failures(session: MagicMock) -> None:
    session.post.return_value = response({"__type": "WAFInvalidParameterException"}, 400)
    with pytest.raises(AwsWafError, match="WAFInvalidParameterException"):
        validate_credentials(config(), CREDENTIALS)
    session.close.assert_called_once()


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"aws_access_key_id": ""}, "access key ID"),
        ({"aws_secret_access_key": ""}, "secret access key"),
        ({"scope": "invalid"}, "scope"),
        ({"aws_region": "us-east-1.example.com"}, "region"),
        ({"aws_region": "https://example.com"}, "region"),
    ],
)
def test_invalid_configuration_does_not_send_credentials(overrides: dict[str, str], expected: str) -> None:
    with scripted_network([]) as network:
        valid, reason = AwsWafSource().validate_credentials(config(**overrides), team_id=1)
    assert not valid and reason and expected in reason
    assert network.requests_log == []


def test_unknown_schema_and_api_version_fail_before_requests() -> None:
    with scripted_network([]) as network:
        assert validate_credentials(config(), CREDENTIALS, "unknown") == (False, "Unknown AWS WAF table: unknown")
        valid, reason = validate_credentials(config(), CREDENTIALS, api_version="2015-08-24")
    assert not valid and reason and "Unsupported AWS WAF API version" in reason
    result = driver().run("unknown", [])
    assert isinstance(result.raised, ValueError)
    assert "Unknown AWS WAF table" in str(result.raised)
    assert network.requests_log == []
    assert result.requests == []


NOW = datetime(2026, 10, 16, 12, 30, tzinfo=UTC)


def targets(session: MagicMock) -> list[str]:
    return [call.kwargs["headers"]["X-Amz-Target"].split(".")[-1] for call in session.post.call_args_list]


def payloads(session: MagicMock) -> list[dict[str, Any]]:
    return [json.loads(call.kwargs["data"]) for call in session.post.call_args_list]


def rows_for(table: str, **kwargs: Any) -> list[dict[str, Any]]:
    with patch(f"{MODULE}.utc_now", return_value=NOW):
        stream = aws_waf_source(config(**kwargs.pop("overrides", {})), CREDENTIALS, table, manager(), **kwargs)
        return [row for batch in cast(Iterable[list[dict[str, Any]]], stream.items()) for row in batch]


def test_managed_rule_groups_merge_summary_and_description(session: MagicMock) -> None:
    summary = {"VendorName": "AWS", "Name": "AWSManagedRulesCommonRuleSet", "VersioningSupported": True}
    session.post.side_effect = [
        response({"ManagedRuleGroups": [summary]}),
        response({"VersionName": "Version_1.0", "Capacity": 700, "Rules": [{"Name": "NoUserAgent_HEADER"}]}),
    ]
    rows = rows_for("managed_rule_groups")
    assert targets(session) == ["ListAvailableManagedRuleGroups", "DescribeManagedRuleGroup"]
    assert payloads(session)[1] == {"Scope": "REGIONAL", "VendorName": "AWS", "Name": "AWSManagedRulesCommonRuleSet"}
    assert rows == [
        {
            "vendor_name": "AWS",
            "name": "AWSManagedRulesCommonRuleSet",
            "versioning_supported": True,
            "version_name": "Version_1.0",
            "capacity": 700,
            "rules": [{"Name": "NoUserAgent_HEADER"}],
            "region": "eu-west-1",
            "scope": "REGIONAL",
        }
    ]


@pytest.mark.parametrize("scope", ["REGIONAL", "CLOUDFRONT"])
def test_protected_resources_cover_every_resource_type(session: MagicMock, scope: str) -> None:
    web_acl = {"ARN": "arn:aws:wafv2:eu-west-1:123456789012:regional/webacl/main/id", "Id": "id", "Name": "main"}
    alb_arn = "arn:aws:elasticloadbalancing:eu-west-1:123456789012:loadbalancer/app/example/1"
    responses = {
        "ListWebACLs": response({"WebACLs": [web_acl]}),
        "APPLICATION_LOAD_BALANCER": response({"ResourceArns": [alb_arn]}),
        "AGENTCORE_GATEWAY": response({"__type": "WAFInvalidParameterException"}, 400),
    }

    def post(*args: Any, **kwargs: Any) -> requests.Response:
        payload = json.loads(kwargs["data"])
        key = payload.get("ResourceType") or kwargs["headers"]["X-Amz-Target"].split(".")[-1]
        return responses.get(key, response({"ResourceArns": []}))

    session.post.side_effect = post
    rows = rows_for("protected_resources", overrides={"scope": scope})
    if scope == "CLOUDFRONT":
        assert rows == []
        session.post.assert_not_called()
        return
    assert [payload.get("ResourceType") for payload in payloads(session)[1:]] == [
        "APPLICATION_LOAD_BALANCER",
        "API_GATEWAY",
        "APPSYNC",
        "COGNITO_USER_POOL",
        "APP_RUNNER_SERVICE",
        "VERIFIED_ACCESS_INSTANCE",
        "AMPLIFY",
        "AGENTCORE_GATEWAY",
    ]
    assert rows == [
        {
            "web_acl_arn": web_acl["ARN"],
            "web_acl_id": "id",
            "web_acl_name": "main",
            "resource_type": "APPLICATION_LOAD_BALANCER",
            "resource_arn": alb_arn,
            "region": "eu-west-1",
            "scope": "REGIONAL",
        }
    ]


@pytest.mark.parametrize(
    "last_value,expected_start",
    [
        (None, NOW - timedelta(hours=3)),
        (NOW - timedelta(hours=5), NOW - timedelta(hours=3)),
        ((NOW - timedelta(minutes=20)).isoformat(), NOW - timedelta(minutes=20)),
    ],
)
def test_sampled_requests_window_rules_and_header_redaction(
    session: MagicMock, last_value: Any, expected_start: datetime
) -> None:
    web_acl = {
        "ARN": "arn:aws:wafv2:eu-west-1:123456789012:regional/webacl/main/id",
        "Id": "id",
        "Name": "main",
        "Rules": [
            {"Name": "sampled", "VisibilityConfig": {"MetricName": "sampled-rule", "SampledRequestsEnabled": True}},
            {"Name": "unsampled", "VisibilityConfig": {"MetricName": "quiet-rule", "SampledRequestsEnabled": False}},
        ],
    }
    sample = {
        "Request": {
            "ClientIP": "192.0.2.10",
            "Country": "DE",
            "URI": "/login",
            "Method": "POST",
            "HTTPVersion": "HTTP/2.0",
            "Headers": [{"Name": "Cookie", "Value": "session=fake"}, {"Name": "User-Agent", "Value": "curl"}],
        },
        "Weight": 2,
        "Timestamp": (NOW - timedelta(minutes=5)).timestamp(),
        "Action": "BLOCK",
    }
    session.post.side_effect = [
        response({"WebACLs": [{"Id": "id", "Name": "main", "ARN": web_acl["ARN"]}]}),
        response({"WebACL": web_acl}),
        response(
            {
                "SampledRequests": [sample],
                "PopulationSize": 40,
                "TimeWindow": {
                    "StartTime": expected_start.timestamp(),
                    "EndTime": (NOW - timedelta(minutes=2)).timestamp(),
                },
            }
        ),
        response({"SampledRequests": [], "TimeWindow": {"EndTime": NOW.timestamp()}}),
    ]
    rows = rows_for("sampled_requests", incremental_last_value=last_value)
    assert targets(session) == ["ListWebACLs", "GetWebACL", "GetSampledRequests", "GetSampledRequests"]
    assert payloads(session)[3]["TimeWindow"] == {
        "StartTime": (NOW - timedelta(minutes=2)).timestamp(),
        "EndTime": NOW.timestamp(),
    }
    assert payloads(session)[2] == {
        "WebAclArn": web_acl["ARN"],
        "RuleMetricName": "sampled-rule",
        "Scope": "REGIONAL",
        "TimeWindow": {"StartTime": expected_start.timestamp(), "EndTime": NOW.timestamp()},
        "MaxItems": 500,
    }
    [row] = rows
    assert row["headers"] == [{"Name": "Cookie", "Value": "[REDACTED]"}, {"Name": "User-Agent", "Value": "curl"}]
    assert "session=fake" not in json.dumps(row, default=str)
    assert {key: row[key] for key in ("client_ip", "uri", "http_version", "action", "weight", "population_size")} == {
        "client_ip": "192.0.2.10",
        "uri": "/login",
        "http_version": "HTTP/2.0",
        "action": "BLOCK",
        "weight": 2,
        "population_size": 40,
    }
    assert row["timestamp"] == NOW - timedelta(minutes=5)
    assert row["rule_metric_name"] == "sampled-rule"
    assert len(row["id"]) == 64


@pytest.mark.parametrize("scope,region_filter", [("REGIONAL", True), ("CLOUDFRONT", False)])
def test_request_metrics_from_cloudwatch(session: MagicMock, scope: str, region_filter: bool) -> None:
    regional = {
        "Namespace": "AWS/WAFV2",
        "MetricName": "BlockedRequests",
        "Dimensions": [
            {"Name": "WebACL", "Value": "main"},
            {"Name": "Rule", "Value": "ALL"},
            {"Name": "Region", "Value": "us-east-1"},
        ],
    }
    cloudfront = {
        "Namespace": "AWS/WAFV2",
        "MetricName": "AllowedRequests",
        "Dimensions": [{"Name": "WebACL", "Value": "edge"}, {"Name": "Rule", "Value": "ALL"}],
    }
    hour = NOW.replace(minute=0) - timedelta(hours=1)
    session.post.side_effect = [
        response({"Metrics": [regional], "NextToken": "metrics-2"}),
        response({"Metrics": [cloudfront]}),
        response(
            {
                "MetricDataResults": [{"Id": "m0", "Timestamps": [hour.timestamp()], "Values": [5.0]}],
                "NextToken": "data-2",
            }
        ),
        response(
            {"MetricDataResults": [{"Id": "m0", "Timestamps": [NOW.replace(minute=0).timestamp()], "Values": [7.0]}]}
        ),
    ]
    rows = rows_for(
        "request_metrics",
        overrides={"scope": scope, "aws_region": "us-east-1"},
        incremental_last_value=hour + timedelta(minutes=10),
    )
    calls = session.post.call_args_list
    assert {call.args[0] for call in calls} == {"https://monitoring.us-east-1.amazonaws.com/"}
    assert "/us-east-1/monitoring/aws4_request" in calls[0].kwargs["headers"]["Authorization"]
    assert calls[0].kwargs["headers"]["Content-Type"] == "application/x-amz-json-1.0"
    assert [call.kwargs["headers"]["X-Amz-Target"] for call in calls] == [
        "GraniteServiceVersion20100801.ListMetrics",
        "GraniteServiceVersion20100801.ListMetrics",
        "GraniteServiceVersion20100801.GetMetricData",
        "GraniteServiceVersion20100801.GetMetricData",
    ]
    sent = payloads(session)
    assert ("Dimensions" in sent[0]) is region_filter
    assert sent[1]["NextToken"] == "metrics-2"
    expected_metric = regional if region_filter else cloudfront
    assert sent[2]["MetricDataQueries"] == [
        {"Id": "m0", "MetricStat": {"Metric": expected_metric, "Period": 3600, "Stat": "Sum"}, "ReturnData": True}
    ]
    assert sent[2]["StartTime"] == hour.timestamp()
    assert sent[3]["NextToken"] == "data-2"
    assert [(row["metric_id"], row["timestamp"], row["value"]) for row in rows] == [
        (
            "BlockedRequests|Region=us-east-1|Rule=ALL|WebACL=main"
            if region_filter
            else "AllowedRequests|Rule=ALL|WebACL=edge",
            timestamp,
            value,
        )
        for timestamp, value in [(hour, 5.0), (NOW.replace(minute=0), 7.0)]
    ]


def test_request_metrics_fail_on_a_failed_series(session: MagicMock) -> None:
    metric = {
        "Namespace": "AWS/WAFV2",
        "MetricName": "BlockedRequests",
        "Dimensions": [{"Name": "Region", "Value": "eu-west-1"}],
    }
    session.post.side_effect = [
        response({"Metrics": [metric]}),
        response({"MetricDataResults": [{"Id": "m0", "StatusCode": "InternalError", "Timestamps": [], "Values": []}]}),
    ]
    with pytest.raises(AwsWafRetryableError, match="InternalError"):
        rows_for("request_metrics")


WEB_ACL_ARN = "arn:aws:wafv2:eu-west-1:123456789012:regional/webacl/main/id"
RULE_GROUP_ARN = "arn:aws:wafv2:eu-west-1:123456789012:regional/rulegroup/limits/group-id"


def rate_rule(name: str, aggregate: str) -> dict[str, Any]:
    return {"Name": name, "Statement": {"RateBasedStatement": {"Limit": 100, "AggregateKeyType": aggregate}}}


def group_rule(name: str) -> dict[str, Any]:
    return {"Name": name, "Statement": {"RuleGroupReferenceStatement": {"ARN": RULE_GROUP_ARN}}}


def test_rate_based_managed_keys_cover_direct_and_rule_group_rules(session: MagicMock) -> None:
    second_acl = {"ARN": WEB_ACL_ARN + "2", "Id": "id2", "Name": "second"}
    responses = {
        ("ListWebACLs", None): response({"WebACLs": [{"ARN": WEB_ACL_ARN, "Id": "id", "Name": "main"}, second_acl]}),
        ("GetWebACL", "main"): response(
            {
                "WebACL": {
                    "ARN": WEB_ACL_ARN,
                    "Id": "id",
                    "Name": "main",
                    "Rules": [
                        rate_rule("per-ip", "IP"),
                        rate_rule("per-key", "CUSTOM_KEYS"),
                        rate_rule("removed", "FORWARDED_IP"),
                        group_rule("shared-limits"),
                        {"Name": "geo", "Statement": {"GeoMatchStatement": {"CountryCodes": ["DE"]}}},
                    ],
                }
            }
        ),
        ("GetWebACL", "second"): response({"WebACL": {**second_acl, "Rules": [group_rule("limits-again")]}}),
        ("GetRuleGroup", None): response(
            {"RuleGroup": {"Rules": [rate_rule("burst", "FORWARDED_IP"), rate_rule("global", "CONSTANT")]}}
        ),
        ("GetRateBasedStatementManagedKeys", "per-ip"): response(
            {
                "ManagedKeysIPV4": {"IPAddressVersion": "IPV4", "Addresses": ["192.0.2.1/32", "198.51.100.7/32"]},
                "ManagedKeysIPV6": {"IPAddressVersion": "IPV6", "Addresses": ["2001:db8::1/128"]},
            }
        ),
        ("GetRateBasedStatementManagedKeys", "removed"): response({"__type": "WAFNonexistentItemException"}, 400),
        ("GetRateBasedStatementManagedKeys", "burst"): response(
            {"ManagedKeysIPV4": {"IPAddressVersion": "IPV4", "Addresses": ["203.0.113.9/32"]}}
        ),
    }

    def post(*args: Any, **kwargs: Any) -> requests.Response:
        operation = kwargs["headers"]["X-Amz-Target"].split(".")[-1]
        payload = json.loads(kwargs["data"])
        name = payload.get("RuleName") or (payload.get("Name") if operation == "GetWebACL" else None)
        return responses[(operation, name)]

    session.post.side_effect = post
    rows = rows_for("rate_based_managed_keys")
    assert targets(session).count("GetRuleGroup") == 1
    managed_key_requests = [payload for payload in payloads(session) if "RuleName" in payload]
    assert managed_key_requests == [
        {"Scope": "REGIONAL", "WebACLName": "main", "WebACLId": "id", "RuleName": "per-ip"},
        {"Scope": "REGIONAL", "WebACLName": "main", "WebACLId": "id", "RuleName": "removed"},
        {
            "Scope": "REGIONAL",
            "WebACLName": "main",
            "WebACLId": "id",
            "RuleName": "burst",
            "RuleGroupRuleName": "shared-limits",
        },
        {
            "Scope": "REGIONAL",
            "WebACLName": "second",
            "WebACLId": "id2",
            "RuleName": "burst",
            "RuleGroupRuleName": "limits-again",
        },
    ]
    assert [
        (row["web_acl_name"], row["rule_group_rule_name"], row["rule_name"], row["ip_address_version"], row["address"])
        for row in rows
    ] == [
        ("main", None, "per-ip", "IPV4", "192.0.2.1/32"),
        ("main", None, "per-ip", "IPV4", "198.51.100.7/32"),
        ("main", None, "per-ip", "IPV6", "2001:db8::1/128"),
        ("main", "shared-limits", "burst", "IPV4", "203.0.113.9/32"),
        ("second", "limits-again", "burst", "IPV4", "203.0.113.9/32"),
    ]
    assert len({row["id"] for row in rows}) == len(rows)
    assert rows[3]["id"] == f"{WEB_ACL_ARN}|shared-limits|burst|203.0.113.9/32"


@pytest.mark.parametrize(
    "last_value,expected_days",
    [
        (None, [NOW.replace(hour=0, minute=0) - timedelta(days=offset) for offset in range(13, 0, -1)]),
        (
            NOW - timedelta(days=60),
            [NOW.replace(hour=0, minute=0) - timedelta(days=offset) for offset in range(13, 0, -1)],
        ),
        (
            (NOW.replace(hour=0, minute=0) - timedelta(days=2)).isoformat(),
            [NOW.replace(hour=0, minute=0) - timedelta(days=offset) for offset in (2, 1)],
        ),
        (NOW.replace(hour=0, minute=0), []),
    ],
)
def test_bot_traffic_top_paths_read_complete_days_with_pagination(
    session: MagicMock, last_value: Any, expected_days: list[datetime]
) -> None:
    edge_acl = {"ARN": WEB_ACL_ARN + "-edge", "Id": "edge", "Name": "edge"}

    def post(*args: Any, **kwargs: Any) -> requests.Response:
        payload = json.loads(kwargs["data"])
        if "WebAclArn" not in payload:
            return response({"WebACLs": [{"ARN": WEB_ACL_ARN, "Id": "id", "Name": "main"}, edge_acl]})
        if payload["WebAclArn"] == edge_acl["ARN"]:
            return response({"__type": "WAFFeatureNotIncludedInPricingPlanException"}, 400)
        start = datetime.fromtimestamp(payload["TimeWindow"]["StartTime"], UTC)
        if start == expected_days[-1] and "NextMarker" not in payload:
            return response(
                {
                    "PathStatistics": [
                        {
                            "Path": "/docs",
                            "RequestCount": 30,
                            "Percentage": 60.0,
                            "TopBots": [{"BotName": "examplebot", "RequestCount": 30, "Percentage": 100.0}],
                        }
                    ],
                    "TotalRequestCount": 50,
                    "NextMarker": "paths-2",
                }
            )
        if start == expected_days[-1]:
            return response(
                {"PathStatistics": [{"Path": "/blog", "RequestCount": 20, "Percentage": 40.0}], "TotalRequestCount": 50}
            )
        return response({"PathStatistics": [], "TotalRequestCount": 0})

    session.post.side_effect = post
    rows = rows_for("bot_traffic_top_paths", incremental_last_value=last_value)
    if not expected_days:
        assert rows == []
        session.post.assert_not_called()
        return
    path_requests = [payload for payload in payloads(session) if payload.get("WebAclArn") == WEB_ACL_ARN]
    assert [datetime.fromtimestamp(payload["TimeWindow"]["StartTime"], UTC) for payload in path_requests] == [
        *expected_days,
        expected_days[-1],
    ]
    assert all(
        payload["TimeWindow"]["EndTime"] - payload["TimeWindow"]["StartTime"] == 86400
        and payload["Limit"] == 100
        and payload["NumberOfTopTrafficBotsPerPath"] == 10
        for payload in path_requests
    )
    assert path_requests[-1]["NextMarker"] == "paths-2"
    edge_requests = [payload for payload in payloads(session) if payload.get("WebAclArn") == edge_acl["ARN"]]
    assert len(edge_requests) == 1
    assert [(row["date"], row["path"], row["request_count"], row["total_request_count"]) for row in rows] == [
        (expected_days[-1], "/docs", 30, 50),
        (expected_days[-1], "/blog", 20, 50),
    ]
    assert rows[0]["top_bots"] == [{"BotName": "examplebot", "RequestCount": 30, "Percentage": 100.0}]


@pytest.mark.parametrize(
    "table,operation,key,item,extra_payload",
    [
        (
            "settlement_records",
            "ListSettlementRecords",
            "Settlements",
            {
                "Timestamp": (NOW - timedelta(hours=1)).timestamp(),
                "RequestTimestamp": (NOW - timedelta(hours=1, seconds=2)).timestamp(),
                "PayerAddress": "0xpayer-example",
                "WalletAddress": "0xwallet-example",
                "Status": "PENDING",
                "Amount": "0.01",
                "Currency": "USDC",
                "RequestId": "request-1",
                "ContentPath": "/articles/one",
                "WebAclArn": WEB_ACL_ARN,
            },
            {"SortBy": "TIMESTAMP", "SortOrder": "ASC", "Limit": 100},
        ),
        (
            "revenue_statistics",
            "GetRevenueStatisticsTimeSeries",
            "DataPoints",
            {
                "Date": (NOW - timedelta(hours=1)).timestamp(),
                "MonetizeServedCount": 12,
                "SettledCount": 3,
                "TotalAmount": "0.03",
            },
            {"StatisticType": "DATE_HISTOGRAM", "Interval": "HOURLY", "Limit": 10000},
        ),
    ],
)
@pytest.mark.parametrize(
    "last_value,expected_start",
    [
        (None, NOW - timedelta(days=90)),
        (NOW - timedelta(days=120), NOW - timedelta(days=90)),
        (NOW - timedelta(days=2), NOW - timedelta(days=2)),
    ],
)
def test_monetization_tables_window_and_pagination(
    session: MagicMock,
    table: str,
    operation: str,
    key: str,
    item: dict[str, Any],
    extra_payload: dict[str, Any],
    last_value: Any,
    expected_start: datetime,
) -> None:
    session.post.side_effect = [
        response({key: [], "NextMarker": "page-2"}),
        response({key: [item]}),
    ]
    rows = rows_for(table, overrides={"scope": "CLOUDFRONT"}, incremental_last_value=last_value)
    assert targets(session) == [operation, operation]
    first, second = payloads(session)
    assert first == {
        "Scope": "CLOUDFRONT",
        "TimeWindow": {"StartTime": expected_start.timestamp(), "EndTime": NOW.timestamp()},
        "Currency": "USDC",
        **extra_payload,
    }
    assert second == {**first, "NextMarker": "page-2"}
    assert session.post.call_args.args == ("https://wafv2.us-east-1.amazonaws.com/",)
    [row] = rows
    assert row["scope"] == "CLOUDFRONT" and row["region"] == "us-east-1"
    if table == "settlement_records":
        assert row["timestamp"] == NOW - timedelta(hours=1)
        assert row["request_timestamp"] == NOW - timedelta(hours=1, seconds=2)
        assert (row["status"], row["amount"], row["payer_address"]) == ("PENDING", "0.01", "0xpayer-example")
        session.post.side_effect = [
            response({key: [{**item, "Status": "SETTLED", "TransactionId": "0xtransaction-example"}]})
        ]
        [settled] = rows_for(table, overrides={"scope": "CLOUDFRONT"})
        assert settled["id"] == row["id"]
        assert settled["status"] == "SETTLED"
    else:
        assert row["date"] == NOW - timedelta(hours=1)
        assert (row["monetize_served_count"], row["settled_count"], row["total_amount"]) == (12, 3, "0.03")
        assert row["id"] == f"{(NOW - timedelta(hours=1)).isoformat()}|||"


@pytest.mark.parametrize("table", ["settlement_records", "revenue_statistics"])
def test_monetization_tables_skip_regional_scope(session: MagicMock, table: str) -> None:
    assert rows_for(table) == []
    session.post.assert_not_called()
    with scripted_network([]) as network:
        assert validate_credentials(config(), CREDENTIALS, table) == (True, None)
    assert network.requests_log == []
