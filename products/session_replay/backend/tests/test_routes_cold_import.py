import sys
import subprocess

# A fresh interpreter is needed because an already-imported facade hides an import cycle that starts at the routes.
_IMPORT_ROUTES_FIRST = """
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
import django
django.setup()
import products.session_replay.backend.routes
"""


def test_routes_import_first_in_a_fresh_interpreter() -> None:
    result = subprocess.run([sys.executable, "-c", _IMPORT_ROUTES_FIRST], capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr[-2000:]
