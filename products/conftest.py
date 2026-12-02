# NOTE: We attempt to keep this file in sync with posthog/conftest.py
# by importing all of the declarations in that file.

import os
from pathlib import Path

from posthog.conftest import *  # noqa: F401, F403  # legacy: pytest fixtures inherited from root conftest

# When a product runs from its own folder with `--rootdir ../..`, pytest imports this file through a
# relative path, so __file__ reads products/<name>/../../products/conftest.py. abspath removes the `..`
# parts and keeps symlinks as they are, the same as the collection paths that pytest builds.
_PRODUCTS_DIR = Path(os.path.abspath(__file__)).parent

# Subtrees that a product test run skips because another job runs them with its own arguments.
# CI runs each product as one pytest over its whole folder (products/<name>/), so without these
# exclusions that run would also collect them.
# pytest does not call pytest_ignore_collect for a path given on the command line or for its
# parents, so a caller that names one of these directories, or a path inside it, still collects it.
# A caller that names a parent directory loses the subtree, for example an events_json target in
# .github/new-events-schema-targets.txt that lists a whole product directory with a dags/ folder.
# This is a hook and not collect_ignore_glob: a deeper conftest that sets collect_ignore_glob
# replaces the glob list for its subtree, and a glob `*` also matches across `/`.
_EXCLUDED_SUBTREES = frozenset(
    _PRODUCTS_DIR / subtree
    for subtree in (
        # The Django Temporal segment in ci-backend.yml runs it together with posthog/temporal.
        "signals/backend/emission",
        # It has no test_*.py files: its own pytest.ini collects eval_*.py, and people run it by hand.
        # Its conftest changes process state on import (the analytics client, AI keys, a .env load).
        "signals/eval",
        # The stamphog job in ci-python.yml runs `pytest products/stamphog/packages/pr-approval-agent`.
        "stamphog/packages",
        # The vendor jobs in ci-python.yml run each source.
        "warehouse_sources/sources",
    )
)


def pytest_ignore_collect(collection_path: Path) -> bool | None:
    if collection_path in _EXCLUDED_SUBTREES:
        return True
    # Only products/<name>/dags: ci-dagster.yml runs those with `pytest posthog/dags products/*/dags`.
    # A dags/ directory deeper inside a product is product code and stays collected.
    if collection_path.name == "dags" and collection_path.parent.parent == _PRODUCTS_DIR:
        return True
    return None
