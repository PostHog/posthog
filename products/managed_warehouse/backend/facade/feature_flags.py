DATA_WAREHOUSE_SCENE_FLAG = "data-warehouse-scene"
MANAGED_TRINO_QUERY_FLAG = "managed-warehouse-trino-query"
# Either flag gives an organization the managed warehouse.
MANAGED_WAREHOUSE_ACCESS_FLAGS = (MANAGED_TRINO_QUERY_FLAG, DATA_WAREHOUSE_SCENE_FLAG)
# Evaluated for the organization. It gates the Data pane console API on top of having a warehouse.
MANAGED_WAREHOUSE_CONSOLE_FLAG = "managed-warehouse-console"
DATA_MODELING_SHADOW_FLAG = "managed-warehouse-data-modeling-shadow"
# Evaluated for the requesting user. A user with the flag reaches Trino through the canary hostname.
MANAGED_WAREHOUSE_TRINO_CANARY_FLAG = "managed-warehouse-trino-canary"
# Marks an organization whose event, person and group backfills register through Trino.
DUCKLAKE_TRINO_REGISTRATION_FLAG = "managed-warehouse-trino-import-registration"
# Marks an organization whose data imports register through Trino. It is separate from the backfill flag so an
# organization can move backfills and data imports at different times.
DATA_IMPORTS_TRINO_REGISTRATION_FLAG = "managed-warehouse-trino-data-imports-registration"
# Marks an organization whose event, person and group backfills may register in a hoglake catalog. The backend picks
# the path, and this flag only allows it.
HOGLAKE_BACKFILL_REGISTRATION_FLAG = "managed-warehouse-hoglake-backfill-registration"
# Rollout gate for hoglake-backed organizations: it marks those whose data imports go to Gigahog's `team_<id>`
# namespaces. The organization's warehouse backend picks the path, and this flag only allows it.
GIGAHOG_DATA_IMPORTS_FLAG = "managed-warehouse-gigahog-imports"
# Marks a DuckLake-backed organization whose data imports also register in Gigahog, next to the DuckLake
# registration. It does nothing for a hoglake-backed organization.
GIGAHOG_DATA_IMPORTS_SHADOW_FLAG = "managed-warehouse-gigahog-imports-shadow"
DUCKLAKE_DATA_IMPORTS_COPY_FLAG = "ducklake-data-imports-copy-workflow"
