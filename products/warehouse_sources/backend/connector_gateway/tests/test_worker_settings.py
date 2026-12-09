import os
import sys
import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]

# `posthog/settings/test_connector_gateway.py` checks the worker settings themselves. This test checks what the
# worker adds on top: every warehouse source imports under those settings without opening a connection.
# It runs in a fresh interpreter, because `django.setup()` runs once per process. An audit hook refuses and
# records each connection or name lookup for a host other than this machine.
_SCRIPT = """
import sys
import json

LOCAL = {"127.0.0.1", "::1", "localhost", None}
attempts = []


def refuse_remote_hosts(event, args):
    if event == "socket.connect":
        host = args[1][0] if isinstance(args[1], tuple) else None
    elif event == "socket.getaddrinfo":
        host = args[0].decode() if isinstance(args[0], bytes) else args[0]
    else:
        return
    if host not in LOCAL:
        attempts.append(str(host))
        raise OSError("network access is blocked in this test")


sys.addaudithook(refuse_remote_hosts)

import django

django.setup()

from products.warehouse_sources.backend.temporal.data_imports.sources import load_all_sources_or_raise

load_all_sources_or_raise()

print(json.dumps({"attempts": attempts}))
"""


def test_worker_settings_load_every_source_without_network() -> None:
    env = {key: value for key, value in os.environ.items() if key not in {"DEBUG", "TEST", "SECRET_KEY"}}
    env["DJANGO_SETTINGS_MODULE"] = "posthog.settings.connector_gateway"
    env["PYTHONPATH"] = str(REPO_ROOT)

    completed = subprocess.run(
        [sys.executable, "-c", _SCRIPT], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    report = json.loads(completed.stdout.strip().splitlines()[-1])
    assert report == {"attempts": []}
