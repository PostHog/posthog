import io
import logging
import logging.config
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

import structlog
from opentelemetry import (
    context as otel_context,
    trace,
)
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags
from structlog.testing import capture_logs

from posthog.settings import logs


def _record(level: int) -> logging.LogRecord:
    return logging.LogRecord("test", level, __file__, 1, "message", args=(), exc_info=None)


def test_level_filters_split_info_from_warnings() -> None:
    max_info = logs.MaxLevelFilter(logging.INFO)

    assert max_info.filter(_record(logging.INFO))
    assert not max_info.filter(_record(logging.WARNING))


def test_add_otel_trace_context_binds_ids_from_active_span() -> None:
    span_context = SpanContext(
        trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
        span_id=0x00F067AA0BA902B7,
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    token = otel_context.attach(trace.set_span_in_context(NonRecordingSpan(span_context)))
    try:
        event_dict = logs.add_otel_trace_context(logging.getLogger("test"), "info", {"event": "x"})
    finally:
        otel_context.detach(token)
    assert event_dict["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert event_dict["span_id"] == "00f067aa0ba902b7"


def test_add_otel_trace_context_is_noop_without_active_span() -> None:
    event_dict = logs.add_otel_trace_context(logging.getLogger("test"), "info", {"event": "x"})
    assert "trace_id" not in event_dict
    assert "span_id" not in event_dict


def test_bound_context_stays_off_other_loggers_on_the_same_thread() -> None:
    structlog.get_logger("test.binder").bind(bound_by_binder="value")

    with capture_logs() as captured:
        structlog.get_logger("test.other").info("unrelated event")

    assert captured == [{"event": "unrelated event", "log_level": "info"}]


def test_logging_config_can_be_applied() -> None:
    config = dict(logs.LOGGING)
    config["disable_existing_loggers"] = False
    logging.config.dictConfig(config)
    assert logging.getLogger("posthog.github_diagnostics").isEnabledFor(logging.INFO)

    parent = logging.getLogger("posthog")
    previous_level = parent.level
    try:
        parent.setLevel(logging.WARNING)
        assert logging.getLogger("posthog.auth.oidc").isEnabledFor(logging.INFO)
        assert logging.getLogger("posthog.api.snuffle_proxy").isEnabledFor(logging.INFO)
    finally:
        parent.setLevel(previous_level)


def test_default_console_logging_handler_keeps_default_stream() -> None:
    assert "stream" not in logs.LOGGING["handlers"]["console"]


def test_hypercache_info_logs_route_to_stdout_with_warnings_on_stderr() -> None:
    assert logs.LOGGING["handlers"]["console_stdout_info"]["stream"] == "ext://sys.stdout"
    assert "stream" not in logs.LOGGING["handlers"]["console_stderr_warning"]
    assert logs.LOGGING["loggers"]["posthog.storage.hypercache_verifier"]["handlers"] == [
        "console_stdout_info",
        "console_stderr_warning",
    ]
    assert logs.LOGGING["loggers"]["posthog.tasks.hypercache_verification"]["handlers"] == [
        "console_stdout_info",
        "console_stderr_warning",
    ]


@pytest.mark.parametrize("formatter_name", ["json", "default"])
@pytest.mark.parametrize("get_logger", [logging.getLogger, structlog.get_logger], ids=["stdlib", "structlog"])
def test_formatters_scrub_credential_urls(formatter_name: str, get_logger: Callable[[str], Any]) -> None:
    url = "https://user:pw@example.com/a?api_key=abc"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    configurator = logging.config.DictConfigurator(logs.LOGGING)
    handler.setFormatter(configurator.configure_formatter(dict(logs.LOGGING["formatters"][formatter_name])))
    name = f"test.scrub.{formatter_name}.{get_logger.__module__}"
    stdlib_logger = logging.getLogger(name)
    stdlib_logger.addHandler(handler)
    stdlib_logger.setLevel(logging.INFO)
    stdlib_logger.propagate = False
    try:
        try:
            raise ValueError(f"404 for url: {url}")
        except ValueError as error:
            if get_logger is structlog.get_logger:
                get_logger(name).exception(
                    "fetching %s",
                    url,
                    url=url,
                    error=error,
                    target=urlsplit("https://user:pw@example.com/?token=abc"),
                    authorization="Bearer abcdefghijklmnopqrstuvwxyz",
                    request={"headers": {"Authorization": "Bearer zyxwvutsrqponmlkjihgfedcba"}},
                    password="fixture-password-value",
                    key="cache:team:2",
                    duration_seconds=41,
                )
            else:
                get_logger(name).exception(
                    "fetching %s",
                    url,
                    extra={
                        "duration_seconds": 41,
                        "password": "fixture-password-value",
                        "request": SimpleNamespace(path="/search?q=private-search-term"),
                    },
                )
    finally:
        stdlib_logger.removeHandler(handler)

    output = stream.getvalue()
    assert "fetching https://example.com/a?api_key=[REDACTED]" in output
    assert "404 for url: https://example.com/a?api_key=[REDACTED]" in output
    assert "api_key=abc" not in output
    assert "user:pw" not in output
    assert "token=abc" not in output
    assert "abcdefghijklmnopqrstuvwxyz" not in output
    assert "zyxwvutsrqponmlkjihgfedcba" not in output
    assert "fixture-password-value" not in output
    assert "duration_seconds" in output
    assert "private-search-term" not in output
    assert get_logger is logging.getLogger or "cache:team:2" in output
