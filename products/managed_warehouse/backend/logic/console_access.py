from products.managed_warehouse.backend.facade.feature_flags import MANAGED_WAREHOUSE_CONSOLE_FLAG
from products.managed_warehouse.backend.presentation.views import _organization_flag_enabled, is_enabled


def is_console_enabled(organization_id: str) -> bool:
    """Whether the organization has the managed warehouse and the console flag, so the console may show it."""
    return is_enabled(organization_id) and _organization_flag_enabled(MANAGED_WAREHOUSE_CONSOLE_FLAG, organization_id)
