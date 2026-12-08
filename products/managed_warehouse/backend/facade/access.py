from products.managed_warehouse.backend.backends import second_import_target_for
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
    """Whether the organization's data imports are also registered in Gigahog, as a second target.

    True when the flag is on, read from the locally loaded flag definitions only, or when the organization has an
    enabled Hoglake backend beside its DuckLake backend. The flag read makes no network call.

    The trigger asks this for every sync of every organization, so the backend read is made only for an organization
    that the local flag definitions say has the managed warehouse. It is cached for a short time and makes at most
    one control-plane call for each such organization in that time. None when no source gave an answer, which starts
    no second run.
    """
    flag = data_imports_gigahog_shadow_flag(organization_id, only_evaluate_locally=True)
    if flag is True:
        return True
    has_warehouse = data_imports_registration_allowed(organization_id)
    second_target = second_import_target_for(organization_id) if has_warehouse is True else None
    if second_target is True:
        return True
    if has_warehouse is False:
        return None if flag is None else False
    return None if flag is None and second_target is None else False
