"""The connector executor that runs source calls to a customer's system.

This module imports the source registry, so import it from request handlers and workers, or behind
``TYPE_CHECKING``, not from code that runs during ``django.setup()``.
"""

from products.warehouse_sources.backend.connector_gateway.executor import ConnectorExecutor, get_executor

__all__ = ["ConnectorExecutor", "get_executor"]
