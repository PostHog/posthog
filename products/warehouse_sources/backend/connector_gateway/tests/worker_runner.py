"""Runs `source.*` requests through the worker's dispatcher under the worker's Django settings.

The tests start it in a fresh interpreter, because `django.setup()` runs once per process and the test process
already runs it with the test settings. The worker settings give the process a dummy database, so a source that
reads a row raises `ImproperlyConfigured`. This script records every attempt to use the database or to open
a connection to a host other than this machine, and a connection to such a host fails.

It reads one JSON object from stdin and writes one JSON object to stdout:

- `{"mode": "requests", "requests": [<encoded ActionRequest>, ...], "allow_hosts": [...]}` returns the encoded
  responses. The calls can reach this machine and the hosts in `allow_hosts`.
- `{"mode": "orm_probe"}` calls a source that reads the database, and returns its encoded response and events.
- `{"mode": "sweep"}` calls `source.validate_credentials` once for each registered source type with a
  placeholder config, and reports what each call did.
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
    request = ActionRequest(
        request_id="probe",
        action=ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        team=TeamContext(team_id=1, organization_id="org", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type="GatewayOrmProbe", job_inputs={}, integrations=[], api_version=None),
        args={},
        deadline_seconds=10.0,
    )
    return dispatch(request)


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
        request = ActionRequest(
            request_id="sweep",
            action=ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
            team=TeamContext(team_id=1, organization_id="org", region="us", managed_warehouse_target=None),
            config=ResolvedConfig(
                source_type=str(source_type), job_inputs=job_inputs, integrations=[], api_version=None
            ),
            args={},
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
            "outcome": "ok" if error is None else error["kind"],
            "exception_type": None if error is None else error["exception_type"],
            "message": None if error is None else error["message"][:300],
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
    else:
        result = run_sweep()
    sys.stdout.write("\n" + json.dumps(result))


main()
