"""
Connector executor wiring for warehouse_sources.

Views run source connection calls through the executor instead of the source class. The names
load lazily (PEP 562), like `source_management`, because the executor imports the source registry.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from products.warehouse_sources.backend.connector_gateway.executor import ConnectorExecutor, get_executor

__all__ = ["ConnectorExecutor", "get_executor"]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module("products.warehouse_sources.backend.connector_gateway.executor"), name)
