import re
from pathlib import Path

from django.test import SimpleTestCase

import posthog.integrations.shadow as shadow_package

PUSHGATEWAY_NAMES = re.compile(
    r"\b(push_registry|pushed_metrics_registry|push_to_gateway|pushadd_to_gateway|delete_from_gateway)\b"
)
SHADOW_DIR = Path(shadow_package.__file__).parent
SHADOW_BACKEND_FILE = SHADOW_DIR.parent / "backend" / "shadow_backend.py"
SWEEP_COMMAND_FILE = SHADOW_DIR.parents[1] / "management" / "commands" / "shadow_read_integrations.py"


def _shadow_runtime_files() -> list[Path]:
    files = [path for path in sorted(SHADOW_DIR.rglob("*.py")) if "test" not in path.relative_to(SHADOW_DIR).parts]
    files.extend(path for path in (SHADOW_BACKEND_FILE, SWEEP_COMMAND_FILE) if path.exists())
    return files


class TestShadowCodeAvoidsPushgateway(SimpleTestCase):
    def test_finds_the_shadow_modules(self) -> None:
        expected = {SHADOW_DIR / "metrics.py", SHADOW_DIR / "worker.py", SHADOW_DIR / "sweep.py", SWEEP_COMMAND_FILE}
        self.assertTrue(expected.issubset(_shadow_runtime_files()))

    def test_no_shadow_module_references_the_pushgateway(self) -> None:
        for path in _shadow_runtime_files():
            with self.subTest(module=str(path.relative_to(SHADOW_DIR.parents[1]))):
                self.assertIsNone(PUSHGATEWAY_NAMES.search(path.read_text()), f"{path} references the Pushgateway")
