import os
import sys
import subprocess

from django.conf import settings
from django.test import SimpleTestCase

from parameterized import parameterized


class TestLazyNativeImports(SimpleTestCase):
    @parameterized.expand(
        [
            ("common", "products.managed_warehouse.backend.common"),
            (
                "ducklake_copy_data_imports_workflow",
                "products.managed_warehouse.backend.temporal.ducklake_copy_data_imports_workflow",
            ),
            (
                "ducklake_copy_data_modeling_workflow",
                "products.managed_warehouse.backend.temporal.ducklake_copy_data_modeling_workflow",
            ),
            (
                "motherduck",
                "products.warehouse_sources.backend.temporal.data_imports.sources.motherduck.motherduck",
            ),
        ]
    )
    def test_module_import_does_not_load_duckdb_or_polars(self, _name: str, module: str) -> None:
        # duckdb and polars start native threads on import, so a worker that forks after importing these modules must not load them.
        # A test process may already have loaded them, so only a fresh interpreter gives a reliable answer.
        loaded = "import sys; print(sorted(m for m in ('duckdb', 'polars') if m in sys.modules))"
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
