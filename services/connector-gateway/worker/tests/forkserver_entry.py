"""Runs a forkserver with the test handlers: `python -m worker.tests.forkserver_entry <config JSON>`."""

import sys

from ..actions import ActionRegistry
from ..isolation import main


def _load_registry() -> ActionRegistry:
    from .handlers import REGISTRY  # noqa: PLC0415 - the forkserver loads handlers after its bootstrap

    return REGISTRY


if __name__ == "__main__":
    sys.exit(main(sys.argv, load_registry=_load_registry))
