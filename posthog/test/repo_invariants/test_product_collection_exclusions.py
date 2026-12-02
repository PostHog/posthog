import importlib.util
from functools import cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCTS = REPO_ROOT / "products"


@cache
def _products_conftest():
    # CI runs a product from products/<name>/ with `--rootdir ../..`, and pytest then imports the
    # conftest through a path with `..` parts. Load it the same way, so that the hook must normalize it.
    path = PRODUCTS / "signals" / ".." / ".." / "products" / "conftest.py"
    spec = importlib.util.spec_from_file_location("products_conftest_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "relative,ignored",
    [
        ("growth/dags", True),
        ("signals/backend/emission", True),
        ("signals/eval", True),
        ("stamphog/packages", True),
        ("warehouse_sources/sources", True),
        # A dags/ folder below the product's top level is product code.
        ("growth/backend/dags", False),
        ("signals/backend", False),
        ("signals/backend/test", False),
        # pytest reaches a path inside an excluded subtree only when a caller names it.
        ("warehouse_sources/sources/ably", False),
    ],
)
def test_product_runs_skip_only_the_subtrees_other_jobs_run(relative: str, ignored: bool) -> None:
    hook = _products_conftest().pytest_ignore_collect

    assert bool(hook(PRODUCTS / relative)) is ignored
