import time

import pytest
from unittest.mock import patch

from requests import PreparedRequest, Response
from structlog.testing import capture_logs
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.testing import ActivityEnvironment

from posthog.helpers.url_scrubbing import scrub_log_event

from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.context import scoped_job_context
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer import (
    RequestRecord,
    record_request,
)


def _make_request(
    url: str = "https://api.example.com/v1/users", method: str = "GET", body: bytes | str | None = None
) -> PreparedRequest:
    req = PreparedRequest()
    req.prepare(method=method, url=url, data=body)
    return req


def _make_response(status_code: int = 200, body: bytes = b"", content_length: str | None = None) -> Response:
    resp = Response()
    resp.status_code = status_code
    resp._content = body
    if content_length is not None:
        resp.headers["Content-Length"] = content_length
    return resp


@pytest.fixture
def captured_logs():
    """Use structlog's own capture_logs — caplog flattens the event_dict on the way through stdlib."""
    with capture_logs() as logs:
        yield logs


def _entries(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry.get("event", "").startswith("data_imports.http.request")]


@pytest.fixture
def job_ctx():
    with scoped_job_context(
        team_id=99,
        source_type="stripe",
        external_data_source_id="src",
        external_data_schema_id="sch",
        external_data_job_id="run",
    ) as ctx:
        yield ctx


# ---------------------------------------------------------------------------
# Logging behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status_code,expected_level",
    [
        (200, "debug"),
        (201, "debug"),
        (301, "debug"),
        (400, "warning"),
        (404, "warning"),
        (500, "warning"),
        (503, "warning"),
    ],
)
def test_log_level_by_status(captured_logs, status_code: int, expected_level: str):
    request = _make_request()
    response = _make_response(status_code=status_code)

    record_request(request, response, started_at_monotonic=time.monotonic())

    entries = _entries(captured_logs)
    assert entries
    assert entries[-1]["log_level"] == expected_level


def test_log_level_warning_on_exception(captured_logs):
    request = _make_request()

    record_request(
        request,
        None,
        started_at_monotonic=time.monotonic(),
        exception=ConnectionError("boom"),
    )

    entries = _entries(captured_logs)
    assert entries
    assert entries[-1]["log_level"] == "warning"
    assert entries[-1]["error_class"] == "ConnectionError"


def test_log_includes_full_url_and_template(captured_logs):
    """Full URL is logged (not just template); template is also emitted alongside for grouping."""
    request = _make_request(url="https://api.example.com/v1/users/12345?cursor=abc")
    response = _make_response(status_code=200)

    record_request(request, response, started_at_monotonic=time.monotonic())

    entries = _entries(captured_logs)
    assert entries
    entry = entries[-1]
    assert entry["url"] == "https://api.example.com/v1/users/12345?cursor=abc"
    assert entry["url_template"] == "https://api.example.com/v1/users/{id}"


def test_log_redacts_auth_query_params_with_the_shared_log_marker(captured_logs):
    request = _make_request(url="https://api.example.com/?token=fake-secret&client_token=fake-client-token&page=2")
    response = _make_response(status_code=500)

    record_request(request, response, started_at_monotonic=time.monotonic(), redact_values=("fake-client-token",))

    entry = _entries(captured_logs)[-1]
    assert entry["url"] == "https://api.example.com/?token=[REDACTED]&client_token=[REDACTED]&page=2"
    assert scrub_log_event(None, "warning", dict(entry)) == entry


def test_log_redacts_credential_in_non_denylisted_query_param(captured_logs):
    # An API key injected into a param the denylist can't anticipate must still
    # be masked via value-based redaction.
    request = _make_request(url="https://api.example.com/?subscription-key=sk_live_leaky&page=2")
    response = _make_response(status_code=200)

    record_request(request, response, started_at_monotonic=time.monotonic(), redact_values=("sk_live_leaky",))

    entry = _entries(captured_logs)[-1]
    assert "sk_live_leaky" not in entry["url"]
    assert "REDACTED" in entry["url"]
    assert "page=2" in entry["url"]


def test_log_redacts_credential_embedded_in_path_from_url_template(captured_logs):
    # A path-based credential (e.g. Workiz's token-in-URL auth) isn't numeric,
    # UUID, or hex, so `url_template`'s own ID-shaped heuristics won't mask it --
    # it must be caught by value-based redaction like the full `url` field is.
    request = _make_request(url="https://api.workiz.com/api/v1/not-hex-token-value/team/all/")
    response = _make_response(status_code=200)

    record_request(request, response, started_at_monotonic=time.monotonic(), redact_values=("not-hex-token-value",))

    entry = _entries(captured_logs)[-1]
    assert "not-hex-token-value" not in entry["url"]
    assert "not-hex-token-value" not in entry["url_template"]
    assert "REDACTED" in entry["url_template"]


def test_log_includes_job_context_fields(captured_logs, job_ctx):
    request = _make_request()
    response = _make_response(status_code=200)

    record_request(request, response, started_at_monotonic=time.monotonic())

    entry = _entries(captured_logs)[-1]
    assert entry["team_id"] == 99
    assert entry["source_type"] == "stripe"
    assert entry["external_data_job_id"] == "run"


# ---------------------------------------------------------------------------
# RequestRecord shape
# ---------------------------------------------------------------------------


def test_request_record_captures_method_and_sizes(captured_logs):
    request = _make_request(method="POST", body=b"hello world")
    response = _make_response(status_code=200, content_length="42")

    record_request(request, response, started_at_monotonic=time.monotonic() - 0.01)

    entry = _entries(captured_logs)[-1]
    assert entry["method"] == "POST"
    assert entry["request_bytes"] == len(b"hello world")
    assert entry["response_bytes"] == 42
    assert entry["latency_ms"] >= 0


def test_request_record_response_bytes_zero_when_no_content_length(captured_logs):
    """We never touch `.content` (would break streaming) — missing CL → 0."""
    request = _make_request()
    response = _make_response(status_code=200, body=b"hello", content_length=None)

    record_request(request, response, started_at_monotonic=time.monotonic())

    entry = _entries(captured_logs)[-1]
    assert entry["response_bytes"] == 0


def test_request_record_handles_string_body(captured_logs):
    request = _make_request(method="POST", body="hello")  # str, not bytes
    response = _make_response(status_code=200)

    record_request(request, response, started_at_monotonic=time.monotonic())

    entry = _entries(captured_logs)[-1]
    assert entry["request_bytes"] == 5


def test_request_record_dataclass_round_trip():
    record = RequestRecord(
        method="GET",
        url="https://example.com/",
        request_bytes=0,
        response_bytes=10,
        status_code=200,
        latency_ms=5,
        error_class=None,
    )
    assert record.method == "GET"
    assert record.status_code == 200


# ---------------------------------------------------------------------------
# Metrics behavior
# ---------------------------------------------------------------------------


def test_metrics_no_op_when_no_job_context():
    """Without a JobContext, metrics path is skipped silently."""
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.get_http_requests_counter"
    ) as counter:
        record_request(request, response, started_at_monotonic=time.monotonic())

    counter.assert_not_called()


def test_metrics_recorded_on_activity_meter_after_a_request_outside_any_activity(job_ctx):
    buffer = MetricBuffer(1000)
    env = ActivityEnvironment()
    env.metric_meter = Runtime(telemetry=TelemetryConfig(metrics=buffer)).metric_meter
    request = _make_request(url="https://api.stripe.com/v1/charges")
    response = _make_response(status_code=200, content_length="100")

    record_request(request, response, started_at_monotonic=time.monotonic())
    env.run(record_request, request, response, started_at_monotonic=time.monotonic())

    updates = {update.metric.name: update for update in buffer.retrieve_updates()}
    labels = {"source_type": "stripe", "status_class": "2xx"}
    requests = updates["data_import_http_requests_total"]
    assert requests.value == 1
    assert dict(requests.attributes).items() >= {**labels, "team_id": "99", "host": "api.stripe.com"}.items()
    assert updates["data_import_http_response_bytes"].value == 100
    for histogram in ("data_import_http_latency_ms", "data_import_http_response_bytes"):
        attributes = dict(updates[histogram].attributes)
        assert attributes.items() >= labels.items()
        assert "team_id" not in attributes
        assert "host" not in attributes


def test_metrics_no_response_bytes_histogram_when_zero(job_ctx):
    """If response bytes is 0 (missing CL), don't record a 0 in the bytes histogram."""
    request = _make_request()
    response = _make_response(status_code=200, content_length=None)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.get_http_response_bytes_histogram"
    ) as bytes_factory:
        record_request(request, response, started_at_monotonic=time.monotonic())

    bytes_factory.return_value.record.assert_not_called()


def test_observer_swallows_metric_failures(job_ctx, captured_logs):
    """A broken metric backend must not propagate into the request path."""
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.get_http_requests_counter",
        side_effect=RuntimeError("metric broken"),
    ):
        record_request(request, response, started_at_monotonic=time.monotonic())


# ---------------------------------------------------------------------------
# Sample capture wiring
# ---------------------------------------------------------------------------


def test_sample_capture_skipped_without_context():
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.maybe_capture"
    ) as capture:
        record_request(request, response, started_at_monotonic=time.monotonic())

    capture.assert_not_called()


def test_sample_capture_skipped_on_exception(job_ctx):
    request = _make_request()

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.maybe_capture"
    ) as capture:
        record_request(
            request,
            None,
            started_at_monotonic=time.monotonic(),
            exception=ConnectionError("boom"),
        )

    capture.assert_not_called()


def test_sample_capture_called_with_context_and_response(job_ctx):
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.maybe_capture"
    ) as capture:
        record_request(request, response, started_at_monotonic=time.monotonic())

    capture.assert_called_once()
    kwargs = capture.call_args.kwargs
    assert kwargs["request"] is request
    assert kwargs["response"] is response
    assert kwargs["ctx"].team_id == 99


def test_sample_capture_skipped_when_capture_disabled(job_ctx):
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.maybe_capture"
    ) as capture:
        record_request(request, response, started_at_monotonic=time.monotonic(), capture=False)

    capture.assert_not_called()


def test_observer_swallows_sampling_failures(job_ctx):
    """Sampling exception must not leak."""
    request = _make_request()
    response = _make_response(status_code=200)

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.http.observer.maybe_capture",
        side_effect=RuntimeError("sampling broken"),
    ):
        record_request(request, response, started_at_monotonic=time.monotonic())
