"""Runs the connector gateway worker's Flight server with the `source.*` handlers, for the parity tests.

The tests start it in a fresh interpreter under the worker's Django settings, as `worker_runner.py` does,
because `django.setup()` runs once per process. It installs the scripted Postgres failures of
`parity_scenarios.py`, serves on a free port of 127.0.0.1, writes the port as one line to stdout, and stops
when stdin closes.
"""

import os
import sys

# A proxy on this machine would carry a source connection past the test's control.
for _variable in [name for name in os.environ if "proxy" in name.lower()]:
    del os.environ[_variable]

sys.path.insert(0, os.path.join(os.environ["REPO_ROOT"], "services", "connector-gateway"))

from pathlib import Path  # noqa: E402

from worker.actions import REGISTRY  # noqa: E402
from worker.dispatch import InlineDispatcher  # noqa: E402
from worker.server import ConnectorGatewayServer, TlsMaterial, flight_location  # noqa: E402
from worker.settings import WorkerSettings  # noqa: E402
from worker.state import WorkerState  # noqa: E402

from products.warehouse_sources.backend.facade.connector_gateway import (  # noqa: E402
    JWT_SECRETS_NAME,
    parse_signing_keys,
)


def main() -> None:
    dispatcher = InlineDispatcher(REGISTRY, setup_django=True)
    dispatcher._ensure_django()

    from products.warehouse_sources.backend.connector_gateway.tests.parity_scenarios import (  # noqa: PLC0415
        SCENARIO_FILE_ENV,
        install,
    )

    # The test talks plain gRPC on 127.0.0.1, which the worker allows only as a local DEBUG run.
    settings = WorkerSettings(
        flight_host="127.0.0.1",
        flight_port=0,
        jwt_keys=parse_signing_keys(os.environ[JWT_SECRETS_NAME]),
        insecure_dev=True,
        debug=True,
    )
    state = WorkerState(settings.capacity)
    server = ConnectorGatewayServer(
        flight_location(settings.flight_host, settings.flight_port, tls=False),
        dispatcher=dispatcher,
        state=state,
        jwt_keys=settings.jwt_keys,
        tls=TlsMaterial.from_settings(settings),
    )
    with install(Path(os.environ[SCENARIO_FILE_ENV])):
        state.mark_ready()
        sys.stdout.write(f"{server.port}\n")
        sys.stdout.flush()
        sys.stdin.read()
    server.shutdown()


main()
