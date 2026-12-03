import re
import pkgutil
import importlib
import importlib.util
from pathlib import Path

from django.test import SimpleTestCase

import posthog.integrations.shadow as shadow_package

PUSHGATEWAY_NAMES = re.compile(
    r"\b(push_registry|pushed_metrics_registry|push_to_gateway|pushadd_to_gateway|delete_from_gateway)\b"
)
SHADOW_BACKEND_MODULE = "posthog.integrations.backend.shadow_backend"


def _shadow_runtime_modules() -> list[str]:
    names = [
        module.name
        for module in pkgutil.walk_packages(shadow_package.__path__, prefix=f"{shadow_package.__name__}.")
        if ".test" not in module.name
    ]
    if importlib.util.find_spec(SHADOW_BACKEND_MODULE) is not None:
        names.append(SHADOW_BACKEND_MODULE)
    return [shadow_package.__name__, *names]


class TestShadowCodeAvoidsPushgateway(SimpleTestCase):
    def test_finds_the_shadow_modules(self) -> None:
        self.assertTrue(
            {"posthog.integrations.shadow.metrics", "posthog.integrations.shadow.worker"}.issubset(
                _shadow_runtime_modules()
            )
        )

    def test_no_shadow_module_references_the_pushgateway(self) -> None:
        for name in _shadow_runtime_modules():
            with self.subTest(module=name):
                module = importlib.import_module(name)
                source = Path(module.__file__ or "").read_text()
                self.assertIsNone(PUSHGATEWAY_NAMES.search(source), f"{name} references the Pushgateway")
