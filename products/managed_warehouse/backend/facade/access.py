from products.managed_warehouse.backend.backfill_trino import data_imports_gigahog_shadow_flag
from products.managed_warehouse.backend.logic.access import (
    background_loading_configured,
    data_imports_registration_allowed,
    enable_customer_warehouse_access,
    internal_loading_enabled,
    is_internal_warehouse,
)
from products.managed_warehouse.backend.logic.ducklake_copy import data_imports_ducklake_copy_enabled

__all__ = [
    "background_loading_configured",
    "data_imports_gigahog_shadow_enabled",
    "data_imports_registration_allowed",
    "data_imports_ducklake_copy_enabled",
    "enable_customer_warehouse_access",
    "internal_loading_enabled",
    "is_internal_warehouse",
]


def data_imports_gigahog_shadow_enabled(organization_id: str) -> bool | None:
    """The Gigahog shadow registration flag for the organization, from the locally loaded flag definitions only.

    It makes no network call, so the loader thread never waits on a flags request. None when the definitions gave no
    answer.
    """
    return data_imports_gigahog_shadow_flag(organization_id, only_evaluate_locally=True)
