"""Functions data_tools offers to code outside the product."""

from django.db import router

from products.data_tools.backend.models.expression import DataWarehouseExpression
from products.data_tools.backend.models.join import DataWarehouseJoin

__all__ = ["warehouse_joins_and_expressions_read_db_alias"]


def warehouse_joins_and_expressions_read_db_alias() -> str | None:
    """The database alias reads of warehouse joins and expressions run on, or None when the two differ."""
    aliases = {router.db_for_read(DataWarehouseJoin), router.db_for_read(DataWarehouseExpression)}
    return aliases.pop() if len(aliases) == 1 else None
