"""
CDC calls through the connector executor, for warehouse_sources views.

Each helper reads the source model, then runs the CDC call through the executor. The names load
lazily (PEP 562), like `connector_executor`, because the executor imports the source registry.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from products.warehouse_sources.backend.connector_gateway.cdc import (
        check_cdc_prerequisites_for_source,
        cleanup_cdc_resources,
        get_cdc_status,
        recreate_cdc_stream,
        setup_cdc_resources,
    )

__all__ = [
    "check_cdc_prerequisites_for_source",
    "cleanup_cdc_resources",
    "get_cdc_status",
    "recreate_cdc_stream",
    "setup_cdc_resources",
]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module("products.warehouse_sources.backend.connector_gateway.cdc"), name)
