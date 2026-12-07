import os
import logging
import warnings
import threading
from typing import Any

import structlog
from opentelemetry import trace

from posthog.helpers.url_scrubbing import scrub_log_event
from posthog.logging.exceptions import add_otel_exception_attributes
from posthog.settings.base_variables import DEBUG, IS_INTERACTIVE_SHELL, TEST

# Setup logging
LOGGING_FORMATTER_NAME = os.getenv("LOGGING_FORMATTER_NAME", "default")

# The level the interactive shell command restores once the REPL is ready — see
# posthog/management/commands/shell.py. Startup is forced to ERROR below so app-ready
# logs don't clutter the prompt; this is what logging looks like inside the session.
SHELL_LOG_LEVEL = os.getenv("DJANGO_LOG_LEVEL", "INFO")

DEFAULT_LOG_LEVEL = "ERROR" if IS_INTERACTIVE_SHELL else os.getenv("DJANGO_LOG_LEVEL", "ERROR" if TEST else "INFO")

# Third-party warnings that fire during `django.setup()`, before any command's handle()
# runs. They are pure noise in a REPL, so drop them only for interactive shells.
if IS_INTERACTIVE_SHELL:
    warnings.filterwarnings("ignore", message=r"pkg_resources is deprecated.*", category=UserWarning)
    warnings.filterwarnings(
        "ignore", message=r"Accessing the database during app initialization.*", category=RuntimeWarning
    )


class FilterStatsd(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith("statsd.client")


class MaxLevelFilter(logging.Filter):
    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno <= self.level


def add_pid_and_tid(
    logger: logging.Logger, method_name: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    event_dict["pid"] = os.getpid()
    event_dict["tid"] = threading.get_ident()
    return event_dict


def add_otel_trace_context(
    logger: logging.Logger, method_name: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    # Correlate log lines with the active OTel trace (parented off the incoming Envoy `traceparent`)
    # so logs can be matched to their distributed trace. Read at emit time so nested spans get the
    # right span_id; a clean no-op when no valid span is in scope (e.g. OTel disabled).
    span_context = trace.get_current_span().get_span_context()
    if span_context.is_valid:
        event_dict["trace_id"] = format(span_context.trace_id, "032x")
        event_dict["span_id"] = format(span_context.span_id, "016x")
    return event_dict


_STANDARD_RECORD_KEYS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
_SCALAR_TYPES = (str, int, float, bool, type(None))


def add_scalar_extras(
    logger: logging.Logger, method_name: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    record: logging.LogRecord | None = event_dict.get("_record")
    if record is None:
        return event_dict
    for key, value in vars(record).items():
        if key not in _STANDARD_RECORD_KEYS and isinstance(value, _SCALAR_TYPES):
            event_dict[key] = value
    return event_dict


# To enable standard library logs to be formatted via structlog, we add this
# `foreign_pre_chain` to both formatters.
foreign_pre_chain: list[structlog.types.Processor] = [
    add_scalar_extras,
    structlog.contextvars.merge_contextvars,
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.stdlib.add_logger_name,
    structlog.stdlib.add_log_level,
    add_pid_and_tid,
    add_otel_trace_context,
    structlog.stdlib.PositionalArgumentsFormatter(),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.UnicodeDecoder(),
]

structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        *foreign_pre_chain,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=True,
)

# Configure all logs to be handled by structlog `ProcessorFormatter` and
# rendered either as pretty colored console lines or as single JSON lines.
LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": True,
    "formatters": {
        "default": {
            "()": structlog.stdlib.ProcessorFormatter,
            # The default rich formatter prints local variables, which can contain secrets.
            "processors": [
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.format_exc_info,
                scrub_log_event,
                structlog.dev.ConsoleRenderer(colors=DEBUG, exception_formatter=structlog.dev.plain_traceback),
            ],
            "foreign_pre_chain": foreign_pre_chain,
        },
        # Each formatter renders `exc_info` itself, so the shared chain must leave it in place.
        "json": {
            "()": structlog.stdlib.ProcessorFormatter,
            "processors": [
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                add_otel_exception_attributes,
                scrub_log_event,
                structlog.processors.JSONRenderer(),
            ],
            "foreign_pre_chain": foreign_pre_chain,
        },
    },
    "filters": {
        "filter_statsd": {
            "()": "posthog.settings.logs.FilterStatsd",
        },
        "max_level_info": {
            "()": "posthog.settings.logs.MaxLevelFilter",
            "level": logging.INFO,
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": LOGGING_FORMATTER_NAME,
            "filters": ["filter_statsd"],
        },
        "console_stdout_info": {
            "class": "logging.StreamHandler",
            "formatter": LOGGING_FORMATTER_NAME,
            "filters": ["filter_statsd", "max_level_info"],
            "stream": "ext://sys.stdout",
        },
        "console_stderr_warning": {
            "class": "logging.StreamHandler",
            "formatter": LOGGING_FORMATTER_NAME,
            "filters": ["filter_statsd"],
            "level": "WARNING",
        },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "root": {"handlers": ["console"], "level": DEFAULT_LOG_LEVEL},
    "loggers": {
        "posthog.github_diagnostics": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "django": {"handlers": ["console"], "level": DEFAULT_LOG_LEVEL},
        "django.server": {"handlers": ["null"]},  # blackhole Django server logs (this is only needed in DEV)
        "django.utils.autoreload": {
            "handlers": ["null"],
        },  # blackhole Django autoreload logs (this is only needed in DEV)
        "kafka.conn": {"level": "WARN"},  # kafka-python logs are noisy
        # python-tds logs the start of every query at INFO, and a query of the MSSQL warehouse source
        # can hold a customer's row filter values.
        "pytds": {"level": "WARNING"},
        "posthog.caching.warming": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.tasks.alerts": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.tasks.split_person": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.tasks.email": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "products.exports.backend.tasks": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.tasks.ai_observability_usage_report": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Hypercache verify-and-fix can emit expected high-volume INFO bursts.
        # Keep those off stderr so stream-based collectors don't relabel them as errors.
        "posthog.tasks.hypercache_verification": {
            "level": "INFO",
            "handlers": ["console_stdout_info", "console_stderr_warning"],
            "propagate": False,
        },
        "posthog.storage.hypercache_verifier": {
            "level": "INFO",
            "handlers": ["console_stdout_info", "console_stderr_warning"],
            "propagate": False,
        },
        "products.web_analytics.dags.cache_warming": {
            "level": "INFO",
            "handlers": ["console_stdout_info", "console_stderr_warning"],
            "propagate": False,
        },
        # The web analytics warmer logs one line per shape per pass (up to the
        # 400k selection cap) — keep the INFO burst off stderr for the same reason.
        "products.web_analytics.backend.warming": {
            "level": "INFO",
            "handlers": ["console_stdout_info", "console_stderr_warning"],
            "propagate": False,
        },
        "posthog.auth.mfa": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.auth.oidc": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.security.command_exec_audit": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Same clamp: the host guards log a matched out-of-band interaction domain at INFO,
        # while the refusal beside it logs at WARNING, so the gap is invisible without this.
        "posthog.security.url_validation": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.dns_hosts": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.domain_connect": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.inbox_providers": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.models.organization_domain": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.temporal.proxy_service.create": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "posthog.temporal.proxy_service.monitor": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # The posthoganalytics SDK claims the "posthog" logger name and clamps it to WARNING
        # at client init, so the source-registry prewarm's INFO lifecycle logs need an
        # explicit level to be visible.
        "posthog.warehouse_source_prewarm": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Same clamp: the api query budget logs the team and balance behind every would-be 429 at INFO.
        "posthog.api_queries_budget": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Same clamp: the signed-out-with-session-cookie diagnostic in posthog/utils.py logs at INFO.
        "posthog.utils": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Same clamp: the admin console audit log, with the reason staff gave, logs at INFO.
        "posthog.admin.console": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # The Celery worker logs through this logger before it configures logging, and
        # disable_existing_loggers then turns off every existing logger that is not named here.
        "posthog.celery": {"level": "INFO", "handlers": ["console"], "propagate": False},
        # Same disable: `apps.ready()` creates this logger before the Celery worker configures logging,
        # and its ERROR lines are the only record that a deleted user's analytics data was not removed.
        "posthog.user_analytics_deletion": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load": {
            "level": "DEBUG",
            "handlers": ["console"],
            "propagate": False,
        },
        "posthog.models.resource_transfer.inter_project_transferer": {
            "level": "INFO",
            "handlers": ["console"],
            "propagate": False,
        },
        "boto3": {"level": "WARN"},  # boto3 logs are noisy
        "botocore": {"level": "WARN"},  # botocore logs are noisy
    },
}
