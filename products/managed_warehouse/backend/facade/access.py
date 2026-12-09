import structlog

from products.managed_warehouse.backend.backfill_trino import (
    data_imports_gigahog_shadow_flag,
    hoglake_sidecar_ready_for,
)
from products.managed_warehouse.backend.facade.contracts import CPUnavailableError
from products.managed_warehouse.backend.logic.access import (
    background_loading_configured,
    data_imports_registration_allowed,
    enable_customer_warehouse_access,
    internal_loading_enabled,
    is_internal_warehouse,
)
from products.managed_warehouse.backend.logic.ducklake_copy import data_imports_ducklake_copy_enabled

logger = structlog.get_logger(__name__)

__all__ = [
    "background_loading_configured",
    "data_imports_gigahog_shadow_enabled",
    "data_imports_registration_allowed",
    "data_imports_ducklake_copy_enabled",
    "enable_customer_warehouse_access",
    "gigahog_shadow_registration_needed",
    "internal_loading_enabled",
    "is_internal_warehouse",
]


def data_imports_gigahog_shadow_enabled(organization_id: str) -> bool | None:
    """The Gigahog shadow registration flag for the organization, from the locally loaded flag definitions only.

    It makes no network call, so the loader thread never waits on a flags request. None when the definitions gave no
    answer.
    """
    return data_imports_gigahog_shadow_flag(organization_id, only_evaluate_locally=True)


def gigahog_shadow_registration_needed(organization_id: str) -> bool:
    """Whether an organization needs a Gigahog shadow registration run alongside its DuckLake import.

    Returns True either when the explicit shadow rollout flag is enabled or when the organization has an active
    dual-warehouse Hoglake sidecar in Hogtower. Never raises on transient control-plane failures so import completion
    triggers stay non-fatal.
    """
    if data_imports_gigahog_shadow_enabled(organization_id) is True:
        return True
    try:
        return hoglake_sidecar_ready_for(organization_id, use_cache=True)
    except CPUnavailableError as error:
        logger.warning(
            "gigahog_shadow_sidecar_check_failed",
            organization_id=str(organization_id),
            error=str(error),
        )
        return False
