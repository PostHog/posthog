"""Args of the `cdc.*` executor calls that need more than the target.

The field names match the connector gateway contract, which will replace these classes.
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
    schema: str = "public"


@frozen
class CdcSetupResourcesArgs:
    setup: Mapping[str, Any]


@frozen
class CdcRecreateStreamArgs:
    # `schema.table` names.
    tables: list[str]


@frozen
class CdcAlterTablesArgs:
    schema: str
    table: str
    add: bool
    # The `schema.table` names of the source's CDC tables with sync on. Used only when adding.
    active_cdc_tables: list[str]
