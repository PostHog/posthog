import sys
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def model(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("model") / "model.json"
    command = [sys.executable, str(REPO_ROOT / "tools" / "postmono-posthog" / "run.py"), "model"]
    subprocess.run([*command, "--root", str(REPO_ROOT), "--out", str(out)], check=True)
    return out
