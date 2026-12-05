# NOTE: We attempt to keep this file in sync with posthog/conftest.py
# by importing all of the declarations in that file.

import os
from pathlib import Path

import pytest

from posthog.conftest import *  # noqa: F401, F403  # legacy: pytest fixtures inherited from root conftest
from posthog.conftest import pytest_configure as posthog_pytest_configure

# A product run with `--rootdir ../..` imports this file as products/<name>/../../products/conftest.py.
# abspath removes the `..` parts but keeps symlinks, which matches the paths pytest builds from --ignore.
_PRODUCTS_DIR = Path(os.path.abspath(__file__)).parent

# A product run collects its whole folder, so it skips the subtrees that another job runs with its own arguments.
_SUBTREES_RUN_ELSEWHERE = (
    "signals/backend/emission",  # the Temporal segment in ci-backend.yml
    # No test_*.py files, and its conftest changes process state on import (analytics client, AI keys, .env).
    "signals/eval",
    "stamphog/packages",  # the stamphog job in ci-python.yml
    "warehouse_sources/sources",  # the vendor jobs in ci-python.yml
)


def _subtrees_to_ignore(targets: list[Path]) -> list[Path]:
    # ci-dagster.yml runs only `products/*/dags`. A deeper dags/ directory is product code and stays collected.
    top_level_dags = [path for path in _PRODUCTS_DIR.glob("*/dags") if path.is_dir()]
    subtrees = [*(_PRODUCTS_DIR / subtree for subtree in _SUBTREES_RUN_ELSEWHERE), *top_level_dags]
    # pytest-split drops every duration under an --ignore path from its plan. A run that names a subtree,
    # or a path inside it, must keep that subtree, or its shards plan from no durations at all. A run that
    # names a parent directory still loses it, for example a whole-product target in
    # .github/new-events-schema-targets.txt whose product has a dags/ folder.
    return [subtree for subtree in subtrees if not any(target.is_relative_to(subtree) for target in targets)]


# --ignore and not a pytest_ignore_collect hook, because pytest-split's file-granularity plan cannot
# see a hook and would give these durations to shards that never collect them, which can leave a shard
# empty. tryfirst runs this before pytest-split plans in its own pytest_configure.
# This replaces the pytest_configure from the star import, so it calls that one.
@pytest.hookimpl(tryfirst=True)  # type: ignore[no-redef]
def pytest_configure(config: pytest.Config) -> None:
    invocation_dir = config.invocation_params.dir
    targets = [Path(os.path.abspath(invocation_dir / arg.split("::", 1)[0])) for arg in config.args]
    ignored = [str(subtree) for subtree in _subtrees_to_ignore(targets)]
    config.option.ignore = [*(config.option.ignore or []), *ignored]
    posthog_pytest_configure(config)
