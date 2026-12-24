import os
import sys
import subprocess

from django.conf import settings
from django.test import SimpleTestCase

from parameterized import parameterized


class TestImportOrder(SimpleTestCase):
    @parameterized.expand(
        [
            ("prompt_questions", "products.replay_vision.backend.prompt_questions"),
            ("inline_scan", "products.replay_vision.backend.inline_scan"),
            ("scanning", "products.replay_vision.backend.scanning"),
        ]
    )
    def test_module_imports_before_the_temporal_package(self, _name: str, module: str) -> None:
        # A test process has already loaded the temporal package, so only a fresh interpreter sees the cycle.
        result = subprocess.run(
            [sys.executable, "-c", f"import django; django.setup(); import {module}"],
            cwd=settings.BASE_DIR,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "posthog.settings"},
            capture_output=True,
            text=True,
            timeout=180,
        )

        assert result.returncode == 0, result.stderr[-2000:]

    @parameterized.expand(
        [
            ("core_scanners", "products.replay_vision.backend.core.scanners"),
            ("scanner_config", "products.replay_vision.backend.scanner_config"),
        ]
    )
    def test_module_loads_neither_temporalio_nor_the_temporal_package(self, _name: str, module: str) -> None:
        # `core/` must import without temporalio, so a `temporal/` name such as `VideoClock` stays under `TYPE_CHECKING` there.
        loaded = (
            "import sys; print(sorted(m for m in sys.modules if m.split('.')[0] == 'temporalio'"
            " or m.startswith('products.replay_vision.backend.temporal')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", f"import django; django.setup(); import {module}; {loaded}"],
            cwd=settings.BASE_DIR,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "posthog.settings"},
            capture_output=True,
            text=True,
            timeout=180,
        )

        assert result.returncode == 0, result.stderr[-2000:]
        assert result.stdout.strip().splitlines()[-1] == "[]"
