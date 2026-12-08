"""Args and results of the `cdc.*` actions. Setup, cleanup, recreate and alter change the source database."""

from products.warehouse_sources.backend.connector_gateway.contract.actions.base import ActionArgs, ActionResult
from products.warehouse_sources.backend.connector_gateway.contract.envelope import JsonObject


class CdcCheckPrerequisitesArgs(ActionArgs):
    management_mode: str
    tables: list[str]
    setup: JsonObject
    require_ssl: bool = True
    # Without it the source does not exist yet, and the source class runs its own check.
    source_id: str | None = None
    # The source's default schema, `schema` in the executor.
    default_schema: str = "public"


class CdcPrerequisitesResult(ActionResult):
    # The unmet prerequisites, one user-facing message each.
    errors: list[str]


class CdcSourceArgs(ActionArgs):
    source_id: str
    cdc_settings: JsonObject
    require_ssl: bool


class CdcStatusResult(ActionResult):
    slot_name: str | None
    publication_name: str | None
    slot_exists: bool
    publication_exists: bool
    lag_bytes: int | None
    published_tables: list[str]


class CdcSetupResourcesArgs(ActionArgs):
    source_id: str
    setup: JsonObject
    require_ssl: bool


class CdcSourceFieldsResult(ActionResult):
    # The `cdc_*` fields to store on the source. A JSON object, so a new field reaches Django unchanged.
    source_fields: JsonObject
    # A user-facing error from `setup_resources`. The other actions leave it None.
    error: str | None = None


class CdcRecreateStreamArgs(CdcSourceArgs):
    default_schema: str
    tables: list[str]


class CdcAlterTablesArgs(CdcSourceArgs):
    default_schema: str
    # The schema of `table`, `schema` in the executor.
    table_schema: str
    table: str
    add: bool
    active_cdc_tables: list[str]
