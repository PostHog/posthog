# NOTE: We attempt to keep this file in sync with posthog/conftest.py
# by importing all of the declarations in that file.

import os
from pathlib import Path

import pytest

from posthog.conftest import *  # noqa: F401, F403  # legacy: pytest fixtures inherited from root conftest
from posthog.conftest import pytest_configure as posthog_pytest_configure

# When a product runs from its own folder with `--rootdir ../..`, pytest imports this file through a
# relative path, so __file__ reads products/<name>/../../products/conftest.py. abspath removes the `..`
# parts and keeps symlinks as they are, the same as the paths that pytest builds from --ignore.
_PRODUCTS_DIR = Path(os.path.abspath(__file__)).parent

# Subtrees that a product test run skips because another job runs them with its own arguments.
# CI runs each product as one pytest over its whole folder (products/<name>/), so without these
# exclusions that run would also collect them.
_SUBTREES_RUN_ELSEWHERE = (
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


def _subtrees_to_ignore(targets: list[Path]) -> list[Path]:
    # Only products/<name>/dags: ci-dagster.yml runs those with `pytest posthog/dags products/*/dags`.
    # A dags/ directory deeper inside a product is product code and stays collected.
    top_level_dags = [path for path in _PRODUCTS_DIR.glob("*/dags") if path.is_dir()]
    subtrees = [*(_PRODUCTS_DIR / subtree for subtree in _SUBTREES_RUN_ELSEWHERE), *top_level_dags]
    # pytest never ignores a path given on the command line, but pytest-split drops every duration
    # under an --ignore path from its plan. A run that names one of these subtrees, or a path inside
    # it, must keep that subtree, or its shards plan from no durations at all.
    # A run that names a parent directory loses the subtree, for example an events_json target in
    # .github/new-events-schema-targets.txt that lists a whole product directory with a dags/ folder.
    return [subtree for subtree in subtrees if not any(target.is_relative_to(subtree) for target in targets)]


# The exclusions go into --ignore and not into a pytest_ignore_collect hook, because pytest-split's
# file-granularity plan reads --ignore and cannot see a hook. With a hook, the plan would hand the
# durations of these subtrees to shards that never collect them, which unbalances the shards and can
# leave a shard with no tests. tryfirst runs this before pytest-split builds its plan in its own
# pytest_configure.
# Defining pytest_configure here replaces the one that the star import brings in, so this calls it.
@pytest.hookimpl(tryfirst=True)  # type: ignore[no-redef]
def pytest_configure(config: pytest.Config) -> None:
    invocation_dir = config.invocation_params.dir
    targets = [Path(os.path.abspath(invocation_dir / arg.split("::", 1)[0])) for arg in config.args]
    ignored = [str(subtree) for subtree in _subtrees_to_ignore(targets)]
    config.option.ignore = [*(config.option.ignore or []), *ignored]
    posthog_pytest_configure(config)
