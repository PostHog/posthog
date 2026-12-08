"""Args of the `cdc.*` executor calls that need more than the target.

Each field has the name of its field in the contract models (`contract/actions/cdc.py`). The
contract models also carry the source fields that `CDCTarget` holds here, so the executor switches
to them when it sends the calls to the gateway.
"""

from collections.abc import Mapping
from typing import Any

from posthog.dataclasses import frozen


@frozen
class CdcCheckPrerequisitesArgs:
    management_mode: str
    tables: list[str]
    # The request's `cdc_*` setup fields, such as the slot and publication names.
    setup: Mapping[str, Any]
    # The schema that bare table names belong to. Used only for an existing source.
    default_schema: str = "public"


@frozen
class CdcSetupResourcesArgs:
    setup: Mapping[str, Any]


@frozen
class CdcRecreateStreamArgs:
    # `schema.table` names.
    tables: list[str]


@frozen
class CdcAlterTablesArgs:
    table_schema: str
    table: str
    add: bool
    # The `schema.table` names of the source's CDC tables with sync on. Used only when adding.
    active_cdc_tables: list[str]
