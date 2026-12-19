import os
import sys
import subprocess
from pathlib import Path

# A fresh interpreter is needed because an already-imported facade hides an import cycle that starts at the routes.
_IMPORT_ROUTES_FIRST = """
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "posthog.settings")
import django
django.setup()
import products.session_replay.backend.routes
"""


def test_routes_import_first_in_a_fresh_interpreter() -> None:
    # Product test jobs run from the product directory, so the child starts at the repo root to import `posthog`.
    repo_root = Path(__file__).resolve().parents[4]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(repo_root), os.environ.get("PYTHONPATH")]))}
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_ROUTES_FIRST],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=repo_root,
        env=env,
    )

    assert result.returncode == 0, result.stderr[-2000:]
