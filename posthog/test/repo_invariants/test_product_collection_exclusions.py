import importlib.util
from functools import cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCTS = REPO_ROOT / "products"


@cache
def _products_conftest():
    # CI runs a product from products/<name>/ with `--rootdir ../..`, and pytest then imports the
    # conftest through a path with `..` parts. Load it the same way, so that the module must normalize it.
    path = PRODUCTS / "signals" / ".." / ".." / "products" / "conftest.py"
    spec = importlib.util.spec_from_file_location("products_conftest_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "target,subtree,ignored",
    [
        # A product run over its whole folder.
        ("signals", "signals/backend/emission", True),
        ("signals", "signals/dags", True),
        # The jobs that run a subtree name it, or a path inside it, and keep it in their split plan.
        ("growth/dags", "growth/dags", False),
        ("signals/backend/emission", "signals/backend/emission", False),
        ("stamphog/packages/pr-approval-agent", "stamphog/packages", False),
        ("warehouse_sources/sources/ably", "warehouse_sources/sources", False),
    ],
)
def test_product_runs_ignore_only_the_subtrees_they_do_not_name(target: str, subtree: str, ignored: bool) -> None:
    ignores = _products_conftest()._subtrees_to_ignore([PRODUCTS / target])

    assert ((PRODUCTS / subtree) in ignores) is ignored
