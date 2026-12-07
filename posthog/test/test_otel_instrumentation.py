# posthog/test/test_otel_instrumentation.py
import os
import re
import asyncio
import logging
import contextlib
from collections.abc import Callable
from types import SimpleNamespace
from typing import NoReturn

from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

import boto3
import httpx
import redis
import httpcore
import requests
import responses
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError
from botocore.httpsession import URLLib3Session
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.asgi import (
    asgi_getter,
    collect_request_attributes as asgi_collect_request_attributes,
)
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.wsgi import (
    collect_request_attributes as wsgi_collect_request_attributes,
    wsgi_getter,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from opentelemetry.util.types import AttributeValue
from parameterized import parameterized

from posthog.otel_instrumentation import (
    _otel_django_request_hook,
    _otel_django_response_hook,
    _otel_redis_request_hook,
    build_sampler,
    initialize_otel,
    instrument_botocore,
    instrument_httpx_client,
    instrument_redis,
    instrument_requests_client,
)

URL_WITH_CREDENTIALS = "https://user:secret@api.example.com/hooks/secret?token=secret"


def _get_with_requests(url: str, fail: bool) -> None:
    body = requests.ConnectionError(f"cannot reach {url}") if fail else ""
    with responses.RequestsMock() as mocked_responses, contextlib.suppress(requests.ConnectionError):
        mocked_responses.get(re.compile(".*"), body=body)
        requests.get(url)


def _get_with_httpx(url: str, fail: bool) -> None:
    error = httpcore.ConnectError(f"cannot reach {url}") if fail else None
    with (
        mock.patch.object(
            httpcore.ConnectionPool, "handle_request", return_value=httpcore.Response(200), side_effect=error
        ),
        contextlib.suppress(httpx.ConnectError),
    ):
        httpx.get(url)


def _get_with_async_httpx(url: str, fail: bool) -> None:
    async def get() -> None:
        async with httpx.AsyncClient() as client:
            await client.get(url)

    error = httpcore.ConnectError(f"cannot reach {url}") if fail else None
    with (
        mock.patch.object(
            httpcore.AsyncConnectionPool,
            "handle_async_request",
            return_value=httpcore.Response(200),
            side_effect=error,
        ),
        contextlib.suppress(httpx.ConnectError),
    ):
        asyncio.run(get())


def _everything_recorded(span: ReadableSpan) -> str:
    return str((span.attributes, [(event.name, event.attributes) for event in span.events], span.status.description))


class TestOtelInstrumentation(SimpleTestCase):
    def setUp(self):
        super().setUp()
        # Store original levels to restore them after tests
        self.original_root_level = logging.getLogger().level
        self.original_django_otel_logger_level = logging.getLogger("opentelemetry.instrumentation.django").level
        self.original_django_otel_logger_propagate = logging.getLogger("opentelemetry.instrumentation.django").propagate

        # Set to a known, possibly different, state before each test that calls initialize_otel
        logging.getLogger().setLevel(logging.WARNING)
        # For the django_instr_logger, initialize_otel always sets it to DEBUG and propagate=True
        # So, we don't need to change its initial state as much as ensure it's reset.
        logging.getLogger("opentelemetry.instrumentation.django").setLevel(logging.WARNING)
        logging.getLogger("opentelemetry.instrumentation.django").propagate = False

    def tearDown(self):
        # Restore original levels and propagation
        logging.getLogger().setLevel(self.original_root_level)
        django_otel_logger = logging.getLogger("opentelemetry.instrumentation.django")
        django_otel_logger.setLevel(self.original_django_otel_logger_level)
        django_otel_logger.propagate = self.original_django_otel_logger_propagate

        # Clear any potentially set OTel provider to avoid state leakage between tests
        # if initialize_otel was called and set a global provider.
        trace._TRACER_PROVIDER = None

        super().tearDown()

    @mock.patch("posthog.otel_instrumentation.CeleryInstrumentor")
    @mock.patch("posthog.otel_instrumentation.AIOKafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.KafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.PsycopgInstrumentor")
    @mock.patch("posthog.otel_instrumentation.RedisInstrumentor")
    @mock.patch("posthog.otel_instrumentation.DjangoInstrumentor")
    @mock.patch("posthog.otel_instrumentation.BatchSpanProcessor")
    @mock.patch("posthog.otel_instrumentation.OTLPSpanExporter")
    @mock.patch("posthog.otel_instrumentation.TracerProvider")
    @mock.patch("posthog.otel_instrumentation.Resource")
    @mock.patch("opentelemetry.trace.set_tracer_provider")
    @mock.patch.dict(
        os.environ,
        {
            "OTEL_SERVICE_NAME": "test-service",
            "OTEL_SDK_DISABLED": "false",
            "OTEL_PYTHON_LOG_LEVEL": "debug",
        },
        clear=True,
    )
    @mock.patch("posthog.otel_instrumentation.logger")
    def test_initialize_otel_enabled_and_configured(
        self,
        mock_structlog_logger,
        mock_set_tracer_provider,
        mock_resource_cls,
        mock_tracer_provider_cls,
        mock_otlp_exporter_cls,
        mock_batch_processor_cls,
        mock_django_instrumentor_cls,
        mock_redis_instrumentor_cls,
        mock_psycopg_instrumentor_cls,
        mock_kafka_instrumentor_cls,
        mock_aio_kafka_instrumentor_cls,
        mock_celery_instrumentor_cls,
    ):
        # Arrange
        mock_resource_instance = mock.Mock()
        mock_resource_cls.create.return_value = mock_resource_instance

        mock_provider_instance = mock.Mock()
        mock_tracer_provider_cls.return_value = mock_provider_instance

        mock_django_instrumentor_instance = mock.Mock()
        mock_django_instrumentor_cls.return_value = mock_django_instrumentor_instance

        mock_redis_instrumentor_instance = mock.Mock()
        mock_redis_instrumentor_cls.return_value = mock_redis_instrumentor_instance

        mock_psycopg_instrumentor_instance = mock.Mock()
        mock_psycopg_instrumentor_cls.return_value = mock_psycopg_instrumentor_instance

        mock_kafka_instrumentor_instance = mock.Mock()
        mock_kafka_instrumentor_cls.return_value = mock_kafka_instrumentor_instance

        mock_aio_kafka_instrumentor_instance = mock.Mock()
        mock_aio_kafka_instrumentor_cls.return_value = mock_aio_kafka_instrumentor_instance

        # Act
        initialize_otel()

        # Assert
        mock_resource_cls.create.assert_called_once_with(attributes={"service.name": "test-service"})

        # Check TracerProvider call with sampler
        self.assertEqual(mock_tracer_provider_cls.call_count, 1)
        call_args = mock_tracer_provider_cls.call_args
        self.assertEqual(call_args[1]["resource"], mock_resource_instance)
        self.assertIn("sampler", call_args[1])

        mock_otlp_exporter_cls.assert_called_once_with()
        mock_batch_processor_cls.assert_called_once_with(mock_otlp_exporter_cls.return_value)
        mock_provider_instance.add_span_processor.assert_called_once_with(mock_batch_processor_cls.return_value)
        mock_set_tracer_provider.assert_called_once_with(mock_provider_instance)

        mock_django_instrumentor_cls.assert_called_once_with()
        mock_django_instrumentor_instance.instrument.assert_called_once()

        # Assert CeleryInstrumentor call
        mock_celery_instrumentor_cls.assert_called_once_with()
        mock_celery_instrumentor_cls.return_value.instrument.assert_called_once_with(
            tracer_provider=mock_provider_instance
        )

        instrument_call_args = mock_django_instrumentor_instance.instrument.call_args
        self.assertEqual(instrument_call_args[1]["tracer_provider"], mock_provider_instance)
        self.assertEqual(instrument_call_args[1]["request_hook"], _otel_django_request_hook)
        self.assertEqual(instrument_call_args[1]["response_hook"], _otel_django_response_hook)

        # Assert RedisInstrumentor call
        mock_redis_instrumentor_cls.assert_called_once_with()
        mock_redis_instrumentor_instance.instrument.assert_called_once_with(
            tracer_provider=mock_provider_instance, request_hook=_otel_redis_request_hook
        )

        # Assert PsycopgInstrumentor call
        mock_psycopg_instrumentor_cls.assert_called_once_with()
        mock_psycopg_instrumentor_instance.instrument.assert_called_once_with(
            tracer_provider=mock_provider_instance, enable_commenter=False
        )

        # Assert KafkaInstrumentor call
        mock_kafka_instrumentor_cls.assert_called_once_with()
        mock_kafka_instrumentor_instance.instrument.assert_called_once_with(tracer_provider=mock_provider_instance)

        # Assert AIOKafkaInstrumentor call
        mock_aio_kafka_instrumentor_cls.assert_called_once_with()
        mock_aio_kafka_instrumentor_instance.instrument.assert_called_once_with(tracer_provider=mock_provider_instance)

        # Check structlog logging calls
        found_init_success_log = False
        found_sdk_config_log = False
        found_sampler_config_log = False
        for call_args_tuple in mock_structlog_logger.info.call_args_list:
            args, kwargs = call_args_tuple
            event_name = args[0] if args else None
            if event_name == "otel_manual_init_status_from_instrumentation_module":
                if kwargs.get("service_name") == "test-service":
                    found_init_success_log = True
            elif event_name == "otel_sdk_logging_config_from_instrumentation_module":
                found_sdk_config_log = True
            elif event_name == "otel_sampler_configured":
                # Check for new env var based logging instead of sampler object properties
                if kwargs.get("sampler_type") == "parentbased_traceidratio" and kwargs.get("sampler_arg") == "0":
                    found_sampler_config_log = True

        self.assertTrue(found_init_success_log, "Expected OTel initialization success log not found or incorrect.")
        self.assertTrue(found_sdk_config_log, "Expected OTel SDK logging configuration log not found.")
        self.assertTrue(found_sampler_config_log, "Expected OTel sampler configuration log not found or incorrect.")

        # Check standard library logger configurations
        root_logger = logging.getLogger()
        self.assertEqual(root_logger.level, logging.DEBUG)  # OTEL_PYTHON_LOG_LEVEL is debug
        django_otel_lib_logger = logging.getLogger("opentelemetry.instrumentation.django")
        self.assertEqual(django_otel_lib_logger.level, logging.DEBUG)  # Always set to DEBUG
        self.assertTrue(django_otel_lib_logger.propagate)

    @mock.patch("posthog.otel_instrumentation.CeleryInstrumentor")
    @mock.patch("posthog.otel_instrumentation.AIOKafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.KafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.PsycopgInstrumentor")
    @mock.patch("posthog.otel_instrumentation.RedisInstrumentor")
    @mock.patch("posthog.otel_instrumentation.DjangoInstrumentor")
    @mock.patch("posthog.otel_instrumentation.logger")
    @mock.patch.dict(os.environ, {"OTEL_SDK_DISABLED": "true", "OTEL_PYTHON_LOG_LEVEL": "info"}, clear=True)
    def test_initialize_otel_disabled(
        self,
        mock_structlog_logger,
        mock_django_instrumentor_cls,
        mock_redis_instrumentor_cls,
        mock_psycopg_instrumentor_cls,
        mock_kafka_instrumentor_cls,
        mock_aio_kafka_instrumentor_cls,
        mock_celery_instrumentor_cls,
    ):
        # Act
        initialize_otel()

        # Assert
        mock_django_instrumentor_cls.return_value.instrument.assert_not_called()
        mock_celery_instrumentor_cls.return_value.instrument.assert_not_called()
        mock_redis_instrumentor_cls.return_value.instrument.assert_not_called()
        mock_psycopg_instrumentor_cls.return_value.instrument.assert_not_called()
        mock_kafka_instrumentor_cls.return_value.instrument.assert_not_called()
        mock_aio_kafka_instrumentor_cls.return_value.instrument.assert_not_called()

        found_disabled_log = False
        for call_args_tuple in mock_structlog_logger.info.call_args_list:
            args, kwargs = call_args_tuple
            event_name = args[0] if args else None
            if event_name == "otel_manual_init_status_from_instrumentation_module":
                if kwargs.get("status") == "disabled":
                    found_disabled_log = True
        self.assertTrue(found_disabled_log, "Expected OTel disabled status log not found or incorrect.")

        # Check standard library logger configurations (logging setup still happens)
        root_logger = logging.getLogger()
        self.assertEqual(root_logger.level, logging.INFO)  # OTEL_PYTHON_LOG_LEVEL is info
        django_otel_lib_logger = logging.getLogger("opentelemetry.instrumentation.django")
        self.assertEqual(django_otel_lib_logger.level, logging.DEBUG)  # Always set to DEBUG
        self.assertTrue(django_otel_lib_logger.propagate)

    def test_otel_django_request_hook(self):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = True
        mock_request = mock.Mock()
        mock_request.path = "/test/path"
        mock_request.method = "GET"

        _otel_django_request_hook(mock_span, mock_request)

        mock_span.set_attribute.assert_any_call("http.method", "GET")
        mock_span.set_attribute.assert_any_call("http.url", "/test/path")
        self.assertEqual(mock_span.set_attribute.call_count, 2)

    def test_otel_django_request_hook_not_recording(self):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_request = mock.Mock()

        _otel_django_request_hook(mock_span, mock_request)

        mock_span.set_attribute.assert_not_called()

    @parameterized.expand([("GET", "GET api/projects/<int:team_id>/insights/"), ("CUSTOM", "HTTP")])
    def test_otel_django_response_hook(self, request_method, expected_span_name):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = True
        mock_request = mock.Mock(method=request_method)
        mock_request.resolver_match.route = "api/projects/<int:team_id>/insights/"
        mock_response = mock.Mock()
        mock_response.status_code = 200

        _otel_django_response_hook(mock_span, mock_request, mock_response)

        mock_span.set_attribute.assert_called_once_with("http.status_code", 200)
        mock_span.update_name.assert_called_once_with(expected_span_name)

    def test_otel_django_response_hook_without_resolved_route(self):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = True
        mock_request = mock.Mock(method="GET", resolver_match=object())
        mock_response = mock.Mock(status_code=404)

        _otel_django_response_hook(mock_span, mock_request, mock_response)

        mock_span.set_attribute.assert_called_once_with("http.status_code", 404)
        mock_span.update_name.assert_not_called()

    def test_otel_django_response_hook_not_recording(self):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_request = mock.Mock()
        mock_response = mock.Mock()

        _otel_django_response_hook(mock_span, mock_request, mock_response)

        mock_span.set_attribute.assert_not_called()

    @mock.patch("posthog.otel_instrumentation.CeleryInstrumentor")
    @mock.patch("posthog.otel_instrumentation.AIOKafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.KafkaInstrumentor")
    @mock.patch("posthog.otel_instrumentation.PsycopgInstrumentor")
    @mock.patch("posthog.otel_instrumentation.RedisInstrumentor")
    @mock.patch("posthog.otel_instrumentation.DjangoInstrumentor")
    @mock.patch("posthog.otel_instrumentation.BatchSpanProcessor")
    @mock.patch("posthog.otel_instrumentation.OTLPSpanExporter")
    @mock.patch("posthog.otel_instrumentation.TracerProvider")
    @mock.patch("posthog.otel_instrumentation.Resource")
    @mock.patch("opentelemetry.trace.set_tracer_provider")
    @mock.patch.dict(
        os.environ,
        {
            "OTEL_SERVICE_NAME": "test-service-custom-sample",
            "OTEL_SDK_DISABLED": "false",
            "OTEL_PYTHON_LOG_LEVEL": "info",
            "OTEL_TRACES_SAMPLER": "parentbased_traceidratio",
            "OTEL_TRACES_SAMPLER_ARG": "0.5",
        },
        clear=True,
    )
    @mock.patch("posthog.otel_instrumentation.logger")
    def test_initialize_otel_with_custom_sampling_ratio(
        self,
        mock_structlog_logger,
        mock_set_tracer_provider,
        mock_resource_cls,
        mock_tracer_provider_cls,
        mock_otlp_exporter_cls,
        mock_batch_processor_cls,
        mock_django_instrumentor_cls,
        mock_redis_instrumentor_cls,
        mock_psycopg_instrumentor_cls,
        mock_kafka_instrumentor_cls,
        mock_aio_kafka_instrumentor_cls,
        mock_celery_instrumentor_cls,
    ):
        # Arrange
        mock_resource_instance = mock.Mock()
        mock_resource_cls.create.return_value = mock_resource_instance
        mock_provider_instance = mock.Mock()
        mock_tracer_provider_cls.return_value = mock_provider_instance

        # Added mock instantiations for kafka instrumentors
        mock_django_instrumentor_instance = mock.Mock()
        mock_django_instrumentor_cls.return_value = mock_django_instrumentor_instance

        mock_redis_instrumentor_instance = mock.Mock()
        mock_redis_instrumentor_cls.return_value = mock_redis_instrumentor_instance

        mock_psycopg_instrumentor_instance = mock.Mock()
        mock_psycopg_instrumentor_cls.return_value = mock_psycopg_instrumentor_instance

        mock_kafka_instrumentor_instance = mock.Mock()
        mock_kafka_instrumentor_cls.return_value = mock_kafka_instrumentor_instance

        mock_aio_kafka_instrumentor_instance = mock.Mock()
        mock_aio_kafka_instrumentor_cls.return_value = mock_aio_kafka_instrumentor_instance

        # Act
        initialize_otel()

        # Assert
        mock_resource_cls.create.assert_called_once_with(attributes={"service.name": "test-service-custom-sample"})

        # Check TracerProvider call with sampler
        self.assertEqual(mock_tracer_provider_cls.call_count, 1)
        call_args = mock_tracer_provider_cls.call_args
        self.assertEqual(call_args[1]["resource"], mock_resource_instance)
        self.assertIn("sampler", call_args[1])

        mock_set_tracer_provider.assert_called_once_with(mock_provider_instance)

        # Check for sampler configured log
        found_sampler_config_log = False
        for call_args_tuple in mock_structlog_logger.info.call_args_list:
            args, kwargs = call_args_tuple
            event_name = args[0] if args else None
            if event_name == "otel_sampler_configured":
                if kwargs.get("sampler_type") == "parentbased_traceidratio" and kwargs.get("sampler_arg") == "0.5":
                    found_sampler_config_log = True
        self.assertTrue(
            found_sampler_config_log, "Expected OTel sampler configuration log with custom ratio not found."
        )

        # Assert KafkaInstrumentor call
        mock_kafka_instrumentor_cls.assert_called_once_with()
        mock_kafka_instrumentor_instance.instrument.assert_called_once_with(tracer_provider=mock_provider_instance)

        # Assert AIOKafkaInstrumentor call
        mock_aio_kafka_instrumentor_cls.assert_called_once_with()
        mock_aio_kafka_instrumentor_instance.instrument.assert_called_once_with(tracer_provider=mock_provider_instance)


class TestOtelSampler(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "query_batch_old_semconv",
                {"http.target": "/api/projects/2/dashboard_v2/query_batch/?refresh=1"},
                None,
                True,
            ),
            ("query_batch_new_semconv", {"url.path": "/api/environments/2/dashboard_v2/query_batch"}, None, True),
            ("other_route", {"http.target": "/api/projects/2/dashboards/"}, None, False),
            (
                "query_batch_unsampled_remote_parent",
                {"http.target": "/api/projects/2/dashboard_v2/query_batch/"},
                False,
                True,
            ),
            ("other_route_sampled_remote_parent", {"http.target": "/api/projects/2/dashboards/"}, True, True),
        ]
    )
    @mock.patch.dict(
        os.environ, {"OTEL_TRACES_SAMPLER": "parentbased_traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0"}, clear=True
    )
    def test_root_span_sampling_by_route(
        self, _case: str, attributes: dict[str, str], parent_sampled: bool | None, expected_sampled: bool
    ) -> None:
        tracer = TracerProvider(sampler=build_sampler()).get_tracer(__name__)
        context = None
        if parent_sampled is not None:
            parent = trace.SpanContext(
                trace_id=1,
                span_id=1,
                is_remote=True,
                trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED if parent_sampled else 0),
            )
            context = trace.set_span_in_context(trace.NonRecordingSpan(parent))

        span = tracer.start_span("GET", context=context, kind=trace.SpanKind.SERVER, attributes=attributes)

        self.assertEqual(span.get_span_context().trace_flags.sampled, expected_sampled)

    @parameterized.expand(
        [
            ("granian_wsgi", "wsgi", None),
            ("granian_wsgi_unsampled_traceparent", "wsgi", "00-00dd1bb1205fa968727449f851a495c1-dc39ce2539f55004-00"),
            ("asgi", "asgi", None),
            ("asgi_unsampled_traceparent", "asgi", "00-00dd1bb1205fa968727449f851a495c1-dc39ce2539f55004-00"),
        ]
    )
    @mock.patch.dict(
        os.environ, {"OTEL_TRACES_SAMPLER": "parentbased_traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0"}, clear=True
    )
    def test_server_request_to_query_batch_is_sampled(self, _case: str, server: str, traceparent: str | None) -> None:
        path = "/api/projects/2/dashboard_v2/query_batch/"
        carrier: dict
        if server == "wsgi":
            # Granian's WSGI environ has no RAW_URI or REQUEST_URI.
            carrier = {
                "REQUEST_METHOD": "POST",
                "PATH_INFO": path,
                "QUERY_STRING": "",
                "SERVER_NAME": "0.0.0.0",
                "SERVER_PORT": "8000",
                "SERVER_PROTOCOL": "HTTP/1.1",
                "HTTP_HOST": "us.example.com",
                "wsgi.url_scheme": "http",
            }
            if traceparent:
                carrier["HTTP_TRACEPARENT"] = traceparent
            attributes = wsgi_collect_request_attributes(carrier)
            context = propagate.extract(carrier, getter=wsgi_getter)
        else:
            headers = [(b"host", b"us.example.com")]
            if traceparent:
                headers.append((b"traceparent", traceparent.encode()))
            carrier = {
                "type": "http",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "query_string": b"",
                "headers": headers,
                "server": ("0.0.0.0", 8000),
                "http_version": "1.1",
            }
            attributes = asgi_collect_request_attributes(carrier)
            context = propagate.extract(carrier, getter=asgi_getter)
        tracer = TracerProvider(sampler=build_sampler()).get_tracer(__name__)

        span = tracer.start_span("POST", context=context, kind=trace.SpanKind.SERVER, attributes=attributes)
        assert isinstance(span, ReadableSpan)

        self.assertTrue(span.get_span_context().trace_flags.sampled)
        if traceparent:
            assert span.parent is not None
            self.assertEqual(format(span.get_span_context().trace_id, "032x"), "00dd1bb1205fa968727449f851a495c1")
            self.assertEqual(format(span.parent.span_id, "016x"), "dc39ce2539f55004")
        else:
            self.assertIsNone(span.parent)


class TestOtelRedisRequestHook(SimpleTestCase):
    def _span_attributes_after_hook(self, instance: object) -> dict[str, AttributeValue]:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        with provider.get_tracer(__name__).start_as_current_span("GET") as span:
            _otel_redis_request_hook(span, instance, ("GET", "some-key"), {})

        return dict(exporter.get_finished_spans()[0].attributes or {})

    def test_cluster_client_command_is_attributed_to_a_backend(self) -> None:
        node = SimpleNamespace(host="cache.example.com", port=6379)
        instance = SimpleNamespace(nodes_manager=SimpleNamespace(startup_nodes={"cache.example.com:6379": node}))

        self.assertEqual(
            self._span_attributes_after_hook(instance),
            {
                "db.system": "redis",
                "db.redis.cluster": True,
                "net.transport": "ip_tcp",
                "net.peer.name": "cache.example.com",
                "net.peer.port": 6379,
            },
        )

    def test_pooled_client_command_is_left_to_the_instrumentor(self) -> None:
        instance = SimpleNamespace(connection_pool=SimpleNamespace(connection_kwargs={"host": "cache.example.com"}))

        self.assertEqual(self._span_attributes_after_hook(instance), {})

    def test_client_that_cannot_be_inspected_still_runs_its_command(self) -> None:
        class ClientWithoutTopology:
            @property
            def nodes_manager(self) -> NoReturn:
                raise RuntimeError("topology unavailable")

        self.assertEqual(self._span_attributes_after_hook(ClientWithoutTopology()), {})


class TestOutboundCallSpans(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        instrument_requests_client(provider)
        self.addCleanup(RequestsInstrumentor().uninstrument)
        instrument_httpx_client(provider)
        self.addCleanup(HTTPXClientInstrumentor().uninstrument)
        instrument_botocore(provider)
        self.addCleanup(BotocoreInstrumentor().uninstrument)

    @parameterized.expand(
        [
            ("requests", _get_with_requests, False),
            ("requests_failed", _get_with_requests, True),
            ("httpx", _get_with_httpx, False),
            ("httpx_failed", _get_with_httpx, True),
            ("httpx_async", _get_with_async_httpx, False),
            ("httpx_async_failed", _get_with_async_httpx, True),
        ]
    )
    def test_span_keeps_only_the_url_origin(self, _case: str, get: Callable[[str, bool], None], fail: bool) -> None:
        get(URL_WITH_CREDENTIALS, fail)

        (span,) = self.exporter.get_finished_spans()
        self.assertEqual(dict(span.attributes or {})["http.url"], "https://api.example.com")
        self.assertEqual(span.status.status_code, StatusCode.ERROR if fail else StatusCode.UNSET)
        self.assertNotIn("secret", _everything_recorded(span))

    def test_redis_spans_record_no_keys_or_values(self) -> None:
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        instrument_redis(provider)
        self.addCleanup(RedisInstrumentor().uninstrument)
        client = redis.Redis.from_url(settings.REDIS_URL)
        key = "provisioning_deep_link:secret-login-token"

        client.set(key, "secret-link-data", ex=60)
        client.get(key)
        with client.pipeline() as pipeline:
            pipeline.get(key).delete(key)
            pipeline.execute()

        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertNotIn("secret", f"{span.name} {_everything_recorded(span)}")

    def test_failed_s3_call_records_only_the_exception_type(self) -> None:
        client = boto3.client(
            "s3",
            endpoint_url="https://storage.example.com",
            region_name="us-east-1",
            aws_access_key_id="test-key-id",
            aws_secret_access_key="test-key",
            config=Config(retries={"total_max_attempts": 1}),
        )
        connection_error = EndpointConnectionError(endpoint_url="https://storage.example.com/bucket/secret")
        with (
            mock.patch.object(URLLib3Session, "send", side_effect=connection_error),
            contextlib.suppress(EndpointConnectionError),
        ):
            client.get_object(Bucket="bucket", Key="secret")

        (span,) = self.exporter.get_finished_spans()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertNotIn("secret", _everything_recorded(span))
