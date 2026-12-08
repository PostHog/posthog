"""Runs `source.*` requests through the worker's dispatcher under the worker's Django settings.

The tests start it in a fresh interpreter, because `django.setup()` runs once per process and the test process
already runs it with the test settings. The worker settings give the process a dummy database, so a source that
reads a row raises `ImproperlyConfigured`. This script records every attempt to use the database or to open
a connection to a host other than this machine, and a connection to such a host fails.

It reads one JSON object from stdin and writes one JSON object to stdout:

- `{"mode": "requests", "requests": [<encoded ActionRequest>, ...], "allow_hosts": [...]}` returns the encoded
  responses. The calls can reach this machine and the hosts in `allow_hosts`.
- `{"mode": "orm_probe"}` calls a source that reads the database, and returns its encoded response and events.
- `{"mode": "sweep"}` runs the `source.validate` action once for each registered source type with a
  placeholder config, and reports what each call did.
- `{"mode": "webhook_sweep"}` runs each `webhook.*` action once for each source type that implements webhooks,
  with a placeholder config, and reports what each call did.
- `{"mode": "orm_action", "request": <encoded ActionRequest>}` runs a `webhook.*`, `cdc.*` or `destination.*`
  request against a call that reads the database, and returns its encoded response and events.
"""

import os
import sys
import json
import time
import signal
import socket
import traceback
from typing import Any, cast

from unittest.mock import patch

SOURCE_TIME_LIMIT_SECONDS = 5

# A proxy on this machine would carry a connection to any host, past the block below.
for _variable in [name for name in os.environ if "proxy" in name.lower()]:
    del os.environ[_variable]

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", None}
allowed_hosts: set[str | None] = set(LOCAL_HOSTS)
events: list[dict[str, str]] = []

_connect = socket.socket.connect
_getaddrinfo = socket.getaddrinfo


def _blocked_connect(self, address):
    host = address[0] if isinstance(address, tuple) else None
    if host not in allowed_hosts and self.family != socket.AF_UNIX:
        events.append({"kind": "network", "detail": str(host)})
        raise OSError("network access is blocked in this test")
    return _connect(self, address)


def _blocked_getaddrinfo(host, *args, **kwargs):
    if host not in allowed_hosts:
        events.append({"kind": "network", "detail": str(host)})
        raise socket.gaierror("network access is blocked in this test")
    return _getaddrinfo(host, *args, **kwargs)


_sleep = time.sleep


def _capped_sleep(seconds):
    # A source retries a refused connection with a backoff, and the sweep must not wait for it.
    _sleep(min(float(seconds), 0.001))


patch.object(time, "sleep", _capped_sleep).start()
patch.object(socket.socket, "connect", _blocked_connect).start()
patch.object(socket, "getaddrinfo", _blocked_getaddrinfo).start()

# Patched before `django.setup()` so that the dummy backend's complaints are recorded, even when a source
# catches the exception that follows.
import django.db.backends.dummy.base as dummy_backend  # noqa: E402


def _recording(name, original):
    def record(*args, **kwargs):
        events.append({"kind": "database", "detail": name})
        return original(*args, **kwargs)

    return record


for _owner, _names in (
    (
        dummy_backend.DatabaseWrapper,
        ("_cursor", "ensure_connection", "_commit", "_savepoint_commit", "_set_autocommit"),
    ),
    # The query compiler quotes a name before it asks for a cursor.
    (dummy_backend.DatabaseOperations, ("quote_name",)),
):
    for _name in _names:
        setattr(_owner, _name, _recording(_name, getattr(_owner, _name)))

sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "services", "connector-gateway"))

from worker.actions import REGISTRY, Deadline  # noqa: E402
from worker.dispatch import InlineDispatcher  # noqa: E402

from products.warehouse_sources.backend.facade.connector_gateway import (  # noqa: E402
    ActionRequest,
    ConnectorAction,
    ResolvedConfig,
    TeamContext,
    ValidateArgs,
    WebhookArgs,
    WebhookInputsUpdatedArgs,
    WebhookSyncEventsArgs,
    build_request,
    decode_request,
    encode_response,
)


def _time_limit(signum, frame):
    raise TimeoutError("the call took longer than the sweep allows")


signal.signal(signal.SIGALRM, _time_limit)
dispatcher = InlineDispatcher(REGISTRY, setup_django=True)


def dispatch(request: ActionRequest) -> dict:
    start = len(events)
    deadline = Deadline(expires_at=time.monotonic() + request.deadline_seconds, is_cancelled=lambda: False)
    response = dispatcher.dispatch(request, deadline)
    return {"response": encode_response(response).decode(), "events": events[start:]}


def allow(hosts: list[str]) -> None:
    for host in hosts:
        allowed_hosts.add(host)
        for _family, _type, _proto, _name, address in _getaddrinfo(host, None):
            allowed_hosts.add(str(address[0]))


def run_orm_probe() -> dict:
    """A source whose credential check reads a row, as a source that the worker cannot serve would."""
    dispatcher._ensure_django()

    from posthog.models import Team

    from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

    class OrmProbe:
        source_type = "GatewayOrmProbe"

        def parse_config(self, job_inputs):
            return job_inputs

        def get_non_retryable_errors(self):
            return {}

        def validate_credentials(self, config, team_id, **kwargs):
            Team.objects.filter(id=team_id).exists()
            return True, None

    cast("dict[str, Any]", SourceRegistry._sources)["GatewayOrmProbe"] = OrmProbe()
    request = build_request(
        action=ConnectorAction.SOURCE_VALIDATE,
        args=ValidateArgs(),
        request_id="probe",
        team=TeamContext(team_id=1, organization_id="org", region="us"),
        config=ResolvedConfig(source_type="GatewayOrmProbe", job_inputs={}),
        deadline_seconds=10.0,
    )
    return dispatch(request)


def _webhook_sweep_args(action: ConnectorAction):
    url = "https://hooks.example.com/w/1"
    if action == ConnectorAction.WEBHOOK_SYNC_EVENTS:
        return WebhookSyncEventsArgs(webhook_url=url, eligible_schema_names=[])
    if action == ConnectorAction.WEBHOOK_INPUTS_UPDATED:
        return WebhookInputsUpdatedArgs(webhook_url=url, inputs={})
    return WebhookArgs(webhook_url=url)


def run_webhook_sweep() -> dict[str, dict]:
    dispatcher._ensure_django()

    from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
    from products.warehouse_sources.backend.temporal.data_imports.sources.tests.contract_harness import (
        native_driver,
        placeholder_configs,
    )

    report: dict[str, dict] = {}
    for source_type in sorted(SourceRegistry.get_registered_types(), key=str):
        source = SourceRegistry.get_source(source_type)
        if not isinstance(source, WebhookSource):
            continue
        driver = native_driver(source)
        if driver is not None:
            report[str(source_type)] = {"outcome": "native_driver", "driver": driver}
            continue
        job_inputs = None
        for config in placeholder_configs(source._config_class):
            try:
                candidate = source.serialize_config(config)
                source.parse_config(candidate)
            except Exception:
                continue
            job_inputs = candidate
            break
        if job_inputs is None:
            report[str(source_type)] = {"outcome": "no_config"}
            continue
        calls: dict[str, dict] = {}
        for action in (a for a in ConnectorAction if str(a).startswith("webhook.")):
            request = build_request(
                action=action,
                args=_webhook_sweep_args(action),
                request_id="webhook-sweep",
                team=TeamContext(team_id=1, organization_id="org", region="us"),
                config=ResolvedConfig(
                    source_type=str(source_type), job_inputs=json.loads(json.dumps(job_inputs, default=str))
                ),
                deadline_seconds=10.0,
            )
            signal.alarm(SOURCE_TIME_LIMIT_SECONDS)
            try:
                outcome = dispatch(request)
            except BaseException:
                calls[str(action)] = {"outcome": "crashed", "detail": traceback.format_exc()[-1500:]}
                continue
            finally:
                signal.alarm(0)
            error = json.loads(outcome["response"])["error"]
            calls[str(action)] = {
                "outcome": "ok" if error is None else f"{error['category']}:{error.get('code') or error.get('kind')}",
                "exception_type": None if error is None else error.get("exception_type"),
                "events": outcome["events"],
            }
        report[str(source_type)] = {"outcome": "ran", "calls": calls}
    return report


def run_orm_action(encoded: str) -> dict:
    """Runs a request against a call that reads a row, as a handler that the worker cannot serve would."""
    dispatcher._ensure_django()

    from posthog.models import Team

    from products.batch_exports.backend.facade import api as batch_exports_api
    from products.warehouse_sources.backend.connector_gateway import cdc_actions, destination_checks
    from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

    def read_a_row(*args, **kwargs):
        Team.objects.filter(id=1).exists()

    class OrmWebhookProbe(WebhookSource):
        source_type = "GatewayWebhookProbe"
        get_source_config = webhook_template = webhook_resource_map = get_webhook_source_manager = None  # type: ignore[assignment]

        def parse_config(self, job_inputs):
            return job_inputs

        def get_non_retryable_errors(self):
            return {}

        get_external_webhook_info = create_webhook = sync_webhook_events = read_a_row
        delete_webhook = webhook_inputs_updated = read_a_row

    class OrmCdcAdapter:
        is_connection_error = classify_error = customer_fixable_error_message = read_a_row
        validate_prerequisites = get_status = setup_resources = cleanup_resources = read_a_row
        recreate_stream = add_table = remove_table = read_a_row

    class OrmCdcProbe(CDCSourceMixin):
        source_type = "GatewayCdcProbe"
        get_source_config = None  # type: ignore[assignment]

        def parse_config(self, job_inputs):
            return job_inputs

        def get_non_retryable_errors(self):
            return {}

        check_cdc_prerequisites = read_a_row

    cast("dict[str, Any]", SourceRegistry._sources)["GatewayWebhookProbe"] = OrmWebhookProbe()
    cast("dict[str, Any]", SourceRegistry._sources)["GatewayCdcProbe"] = OrmCdcProbe()
    request = decode_request(encoded.encode())
    family = str(request.action).split(".")[0]
    patches: list[Any] = []
    if family == "cdc":
        patches = [patch.object(cdc_actions, "get_cdc_adapter_for_type", lambda source_type: OrmCdcAdapter())]
    elif family == "destination":
        patches = [
            patch.dict(destination_checks.DESTINATION_PROBES, {"Postgres": read_a_row}),
            patch.object(batch_exports_api, "execute_destination_test_step", read_a_row),
        ]
    for item in patches:
        item.start()
    try:
        return dispatch(request)
    finally:
        for item in patches:
            item.stop()


def run_requests(encoded: list[str]) -> list[dict]:
    return [dispatch(decode_request(item.encode())) for item in encoded]


def run_sweep() -> dict[str, dict]:
    # Starts Django before the sources import, as the dispatcher does for a call.
    dispatcher._ensure_django()

    from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
    from products.warehouse_sources.backend.temporal.data_imports.sources.tests.contract_harness import (
        native_driver,
        placeholder_configs,
    )

    report: dict[str, dict] = {}
    for source_type in sorted(SourceRegistry.get_registered_types(), key=str):
        source = SourceRegistry.get_source(source_type)
        # A native driver opens connections below the Python socket, where this script cannot block them.
        driver = native_driver(source)
        if driver is not None:
            report[str(source_type)] = {"outcome": "native_driver", "driver": driver}
            continue
        job_inputs = None
        for config in placeholder_configs(source._config_class):
            try:
                candidate = source.serialize_config(config)
                source.parse_config(candidate)
            except Exception:
                continue
            job_inputs = candidate
            break
        if job_inputs is None:
            report[str(source_type)] = {"outcome": "no_config"}
            continue
        request = build_request(
            action=ConnectorAction.SOURCE_VALIDATE,
            args=ValidateArgs(),
            request_id="sweep",
            team=TeamContext(team_id=1, organization_id="org", region="us"),
            config=ResolvedConfig(
                source_type=str(source_type), job_inputs=json.loads(json.dumps(job_inputs, default=str))
            ),
            deadline_seconds=30.0,
        )
        signal.alarm(SOURCE_TIME_LIMIT_SECONDS)
        try:
            outcome = dispatch(request)
        except BaseException:
            report[str(source_type)] = {"outcome": "crashed", "detail": traceback.format_exc()[-1500:]}
            continue
        finally:
            signal.alarm(0)
        response = json.loads(outcome["response"])
        error = response["error"]
        report[str(source_type)] = {
            "outcome": "ok" if error is None else f"{error['category']}:{error.get('code') or error.get('kind')}",
            "exception_type": None if error is None else error.get("exception_type"),
            "events": outcome["events"],
        }
    return report


def main() -> None:
    payload = json.load(sys.stdin)
    allow(payload.get("allow_hosts", []))
    if payload["mode"] == "requests":
        result: object = run_requests(payload["requests"])
    elif payload["mode"] == "orm_probe":
        result = run_orm_probe()
    elif payload["mode"] == "webhook_sweep":
        result = run_webhook_sweep()
    elif payload["mode"] == "orm_action":
        result = run_orm_action(payload["request"])
    else:
        result = run_sweep()
    sys.stdout.write("\n" + json.dumps(result))


main()
